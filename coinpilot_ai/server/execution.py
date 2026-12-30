"""云端 7×24 自动化量化执行引擎（支持 OKX 模拟盘与实盘严格隔离）。

核心能力：
1. 策略实例状态机与同环境同合约互斥保护（复用 LiveStrategyEvaluator，与回测 100% 同源）；
2. 统一可配置风控闸门与全局一键急停（Kill Switch）；
3. 幂等 clOrdId 落库下单、不确定异常查单对账不重发、交易所端硬止损补挂与 ATR 移动止损改单；
4. 定时与手动全量对账（检测交易所止损已触发、人工干预或幽灵持仓）；
5. 统一受控执行入口，同时服务规则策略、桌面控制台及 Phase 3 的 AI Co-pilot / Autonomous 工具。
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP
import logging
import time
from typing import Literal
import uuid

from coinpilot_ai.market.buffer import CandleRow
from coinpilot_ai.market.intervals import BARS, contiguous, shift
from coinpilot_ai.research.evaluator import (
    CandleGapError,
    Direction,
    EntryPlan,
    Environment,
    LivePosition,
    LiveStrategyEvaluator,
    OrderIntent,
    StrategyVersion,
)
from coinpilot_ai.review.journal import aggregate
from coinpilot_ai.review.statistics import statistics as compute_review_statistics
from coinpilot_ai.trading.models import OrderDraft, account_balance_metrics, contracts_to_notional, format_notional_u, instrument_id, notional_to_contracts, number
from coinpilot_ai.trading.risk_policy import (
    ExecutionSource,
    RiskAccountSnapshot,
    RiskDecision,
    RiskOrderContext,
    RiskPolicy,
    evaluate_risk,
)

from .config import OkxCredentials, ServerConfig
from .db import StorageProtocol, json_safe
from .indicators import load_cloud_catalog
from .notify import AlertLevel, AlertNotifier
from .okx_private import OkxApiError, OkxPrivateClient, OkxPrivateProtocol
from .okx_public import OkxPublicClient

logger = logging.getLogger(__name__)

InstanceStatus = Literal["idle", "warming_up", "running", "reduce_only", "paused", "stopped", "error_halted"]
ACTIVE_STATUSES: frozenset[str] = frozenset({"warming_up", "running", "reduce_only"})


def _scope(env: Environment) -> str:
    return f"exec:{env}"


def _round_tick(price: Decimal, tick_sz: object) -> Decimal:
    step = number(tick_sz, "价格步长", positive=True)
    steps = (price / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    aligned_val = steps * step
    return aligned_val if aligned_val > 0 else step


def _decimal_or_zero(value: object) -> Decimal:
    if value in (None, ""):
        return Decimal(0)
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(0)


def _extract_position_for_instrument(
    positions: list[dict[str, object]],
    inst_id: str,
    margin_mode: str,
) -> tuple[Direction, Decimal, Decimal] | None:
    """从 OKX 持仓列表提取指定合约的非零净持仓（方向、张数、开仓均价）。"""
    for pos in positions:
        if pos.get("instId") != inst_id:
            continue
        if margin_mode and pos.get("mgnMode") not in (None, "", margin_mode):
            continue
        raw_pos = _decimal_or_zero(pos.get("pos"))
        if raw_pos == 0:
            continue
        pos_side = str(pos.get("posSide") or "net")
        if pos_side == "long":
            direction: Direction = "long"
        elif pos_side == "short":
            direction = "short"
        else:
            direction = "long" if raw_pos > 0 else "short"
        avg_px = _decimal_or_zero(pos.get("avgPx") or pos.get("markPx") or "0")
        return direction, abs(raw_pos), avg_px
    return None


@dataclass
class _RuntimeHolder:
    evaluator: LiveStrategyEvaluator
    algo_id: str | None = None


class ExecutionEngine:
    """多环境自动化量化执行引擎。"""

    def __init__(
        self,
        store: StorageProtocol,
        public_client: OkxPublicClient,
        config: ServerConfig,
        *,
        private_clients: Mapping[Environment, OkxPrivateProtocol] | None = None,
        notifier: AlertNotifier | None = None,
    ) -> None:
        self.store = store
        self.public_client = public_client
        self.config = config
        self._owns_private = private_clients is None
        self._owns_notifier = notifier is None
        self.clients: dict[Environment, OkxPrivateProtocol] = (
            dict(private_clients)
            if private_clients is not None
            else {
                "demo": OkxPrivateClient("demo", config.okx_demo_credentials, base_url=config.okx_base_url),
                "live": OkxPrivateClient("live", config.okx_live_credentials, base_url=config.okx_base_url),
            }
        )
        self.notifier: AlertNotifier = (
            notifier
            if notifier is not None
            else AlertNotifier(
                telegram_bot_token=config.telegram_bot_token,
                telegram_chat_id=config.telegram_chat_id,
            )
        )
        self._runtimes: dict[tuple[Environment, str], _RuntimeHolder] = {}
        self._locks: dict[Environment, asyncio.Lock] = {"demo": asyncio.Lock(), "live": asyncio.Lock()}
        self._last_equity_snapshot: dict[Environment, float] = {"demo": 0.0, "live": 0.0}
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def client_for(self, env: Environment) -> OkxPrivateProtocol:
        if env not in self.clients:
            raise ValueError(f"不支持的交易环境：{env}")
        return self.clients[env]

    def start(self) -> None:
        if not self.config.execution_enabled or self._task is not None:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="coinpilot-execution-engine")

    async def reload_credentials(self, env: Environment, credentials: OkxCredentials) -> None:
        """热切换指定环境的 OKX 私有客户端凭据（无需重启容器）。"""
        async with self._locks[env]:
            old = self.clients.get(env)
            self.clients[env] = OkxPrivateClient(env, credentials, base_url=self.config.okx_base_url)
            if env == "demo":
                self.config = replace(self.config, okx_demo_credentials=credentials)
            else:
                self.config = replace(self.config, okx_live_credentials=credentials)
            if old is not None and self._owns_private:
                await old.close()

    async def reconfigure_runtime(self, *, execution_enabled: bool, execution_poll_seconds: int) -> None:
        """热更新自动执行循环启停与轮询频率。"""
        self.config = replace(
            self.config,
            execution_enabled=bool(execution_enabled),
            execution_poll_seconds=int(execution_poll_seconds),
        )
        if self.config.execution_enabled:
            if self._task is None or self._task.done():
                self._stop_event.clear()
                self._task = asyncio.create_task(self._loop(), name="coinpilot-execution-engine")
        elif self._task is not None:
            self._stop_event.set()
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def test_credentials(self, env: Environment) -> dict[str, object]:
        """只读核验指定环境 OKX 私有接口连通性（不下单、不返回凭据）。"""
        client = self.client_for(env)
        if not client.configured:
            return {"ok": False, "env": env, "configured": False, "detail": f"{env} 环境尚未配置完整的 OKX 三要素密钥"}
        try:
            cfg_info = await client.get_account_config()
            bal_info = await client.get_balance()
            pos_mode = str(cfg_info.get("posMode") or "")
            total_eq = str(bal_info.get("totalEq") or "")
            return {
                "ok": True,
                "env": env,
                "configured": True,
                "pos_mode": pos_mode,
                "has_balance": bool(total_eq),
                "detail": f"OKX {env} 连接成功（持仓模式：{pos_mode or '未知'}）",
            }
        except Exception as exc:
            return {"ok": False, "env": env, "configured": True, "detail": f"OKX {env} 校验失败：{exc}"}

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._owns_private:
            for client in self.clients.values():
                await client.close()
        if self._owns_notifier:
            await self.notifier.close()

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            for env in ("demo", "live"):
                typed_env: Environment = env
                try:
                    client = self.client_for(typed_env)
                    if client.configured and time.time() - self._last_equity_snapshot[typed_env] >= 300:
                        try:
                            bal = await client.get_balance()
                            await asyncio.to_thread(self._record_equity_snapshot, typed_env, bal)
                        except Exception as exc:
                            logger.debug("定时记录权益快照失败 (%s)：%s", typed_env, exc)
                    instances = await asyncio.to_thread(self.list_instances, typed_env)
                    active = [item for item in instances if item.get("status") in ("running", "reduce_only")]
                    if active:
                        await self.reconcile_env(typed_env)
                        for item in active:
                            inst_id = str(item["instance_id"])
                            try:
                                await self.step_instance(typed_env, inst_id)
                            except Exception as exc:
                                logger.warning("策略实例 %s (%s) 推进失败：%s", inst_id, typed_env, exc)
                except Exception as exc:
                    logger.warning("执行引擎轮询异常 (%s)：%s", typed_env, exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=float(self.config.execution_poll_seconds))
            except asyncio.TimeoutError:
                continue

    def _record_equity_snapshot(
        self,
        env: Environment,
        balance: Mapping[str, object],
        *,
        now: float | None = None,
    ) -> None:
        total_eq, avail_eq, upl = account_balance_metrics(balance)
        if total_eq is None:
            return
        ts = float(now if now is not None else time.time())
        bucket_sec = int(ts // 300) * 300
        self._last_equity_snapshot[env] = ts
        self.store.put_record(
            "equity_snapshot",
            f"{bucket_sec:013d}",
            {
                "time": int(ts * 1000),
                "bucket_sec": bucket_sec,
                "total_eq": str(total_eq),
                "avail_eq": str(avail_eq) if avail_eq is not None else "",
                "upl": str(upl) if upl is not None else "",
            },
            scope=_scope(env),
        )

    # ------------------------------------------------------------------
    # 审计、事件、风控配置与急停
    # ------------------------------------------------------------------

    async def _audit(
        self,
        env: Environment,
        event_type: str,
        title: str,
        message: str,
        *,
        level: AlertLevel = "info",
        data: Mapping[str, object] | None = None,
        push_telegram: bool = False,
    ) -> dict[str, object]:
        payload = json_safe({
            "time": time.time(),
            "env": env,
            "type": event_type,
            "level": level,
            "title": title,
            "message": message,
            "data": dict(data) if data is not None else {},
        })
        assert isinstance(payload, dict)
        await asyncio.to_thread(self.store.append_record, "exec_audit", payload, _scope(env))
        return await self.notifier.emit(
            env=env,
            event_type=event_type,
            title=title,
            message=message,
            level=level,
            data=payload["data"] if isinstance(payload.get("data"), Mapping) else None,
            push_telegram=push_telegram,
        )

    def get_risk_policy(self, env: Environment) -> RiskPolicy:
        raw = self.store.get_record("exec_risk_policy", "default", _scope(env))
        return RiskPolicy.from_mapping(raw)

    async def update_risk_policy(self, env: Environment, raw: Mapping[str, object]) -> RiskPolicy:
        policy = RiskPolicy.from_mapping(raw)
        await asyncio.to_thread(self.store.put_record, "exec_risk_policy", "default", policy.to_dict(), _scope(env))
        await self._audit(env, "risk_policy_updated", "风控配置已更新", "已保存最新账户风控与熔断规则", data=policy.to_dict())
        return policy

    async def trigger_kill_switch(
        self,
        env: Environment,
        active: bool,
        *,
        reason: str = "",
        emergency_close_all: bool = False,
    ) -> dict[str, object]:
        async with self._locks[env]:
            current = self.get_risk_policy(env)
            updated = replace(current, kill_switch=bool(active), kill_switch_reason=reason.strip() if active else "")
            await asyncio.to_thread(self.store.put_record, "exec_risk_policy", "default", updated.to_dict(), _scope(env))

            paused_ids: list[str] = []
            canceled_orders: list[str] = []
            closed_positions: list[dict[str, object]] = []

            if active:
                for key, row in await asyncio.to_thread(self.store.list_records, "exec_instance", _scope(env), 200):
                    if row.get("status") in ACTIVE_STATUSES:
                        row["status"] = "paused"
                        row["last_error"] = reason.strip() or "已触发全局一键急停"
                        row["updated_at"] = time.time()
                        await asyncio.to_thread(self.store.put_record, "exec_instance", key, row, _scope(env))
                        paused_ids.append(key)

                client = self.client_for(env)
                if client.configured:
                    try:
                        pending = await client.get_pending_orders()
                        for order in pending:
                            ord_id = str(order.get("ordId") or "")
                            inst = str(order.get("instId") or "")
                            if ord_id and inst:
                                await client.cancel_order(inst, ord_id=ord_id)
                                canceled_orders.append(ord_id)
                    except Exception as exc:
                        logger.warning("急停撤单部分失败 (%s)：%s", env, exc)

                    if emergency_close_all:
                        try:
                            positions = await client.get_positions()
                            for pos in positions:
                                inst = str(pos.get("instId") or "")
                                raw_sz = _decimal_or_zero(pos.get("pos"))
                                if not inst or raw_sz == 0:
                                    continue
                                pos_side = str(pos.get("posSide") or "net")
                                direction: Direction = (
                                    "long"
                                    if pos_side == "long" or (pos_side == "net" and raw_sz > 0)
                                    else "short"
                                )
                                margin = str(pos.get("mgnMode") or "cross")
                                close_draft = OrderDraft(
                                    instrument=inst,
                                    action="close",
                                    direction=direction,
                                    order_type="market",
                                    size=str(abs(raw_sz)),
                                    margin=margin if margin in ("cross", "isolated") else "cross",
                                    reason="全局急停紧急平仓",
                                    source="emergency",
                                )
                                res = await self._execute_order_unlocked(
                                    env,
                                    close_draft,
                                    source="emergency",
                                    reason=reason or "全局急停紧急平仓",
                                )
                                closed_positions.append(res)
                        except Exception as exc:
                            logger.warning("急停紧急平仓异常 (%s)：%s", env, exc)

            await self._audit(
                env,
                "kill_switch",
                "全局一键急停已激活" if active else "全局一键急停已解除",
                (
                    f"原因：{reason or '用户手动触发'}；已暂停策略 {len(paused_ids)} 个，撤单 {len(canceled_orders)} 笔，紧急平仓 {len(closed_positions)} 笔"
                    if active
                    else "全局急停已解除，可按需重新启动策略实例"
                ),
                level="critical" if active else "warning",
                data={
                    "active": active,
                    "paused_instances": paused_ids,
                    "canceled_orders": canceled_orders,
                    "closed_positions": closed_positions,
                },
                push_telegram=True,
            )
            return {
                "env": env,
                "kill_switch": active,
                "reason": updated.kill_switch_reason,
                "paused_instances": paused_ids,
                "canceled_orders": canceled_orders,
                "closed_positions": closed_positions,
            }

    # ------------------------------------------------------------------
    # 策略实例 CRUD 与生命周期状态机
    # ------------------------------------------------------------------

    def list_instances(self, env: Environment) -> list[dict[str, object]]:
        rows = self.store.list_records("exec_instance", _scope(env), 200)
        return [dict(body, instance_id=key) for key, body in rows]

    def get_instance(self, env: Environment, instance_id: str) -> dict[str, object] | None:
        row = self.store.get_record("exec_instance", instance_id, _scope(env))
        return dict(row, instance_id=instance_id) if row is not None else None

    async def create_instance(
        self,
        env: Environment,
        *,
        name: str,
        instrument: str,
        strategy: Mapping[str, object],
        margin_mode: Literal["cross", "isolated"] = "cross",
        leverage: str | None = None,
        warmup_bars: int = 300,
        sizing_mode: Literal["account_equity", "fixed_budget"] = "account_equity",
        budget_usdt: str | None = None,
    ) -> dict[str, object]:
        inst = instrument_id(instrument)
        if margin_mode not in ("cross", "isolated"):
            raise ValueError("保证金模式须为 cross 或 isolated")
        if sizing_mode not in ("account_equity", "fixed_budget"):
            raise ValueError(f"不支持的计仓模式：{sizing_mode}")
        clean_budget: str | None = None
        if budget_usdt is not None and budget_usdt.strip():
            budget_val = number(budget_usdt, "本金预算 (USDT)", positive=True)
            clean_budget = str(budget_val)
        if sizing_mode == "fixed_budget" and clean_budget is None:
            raise ValueError("固定本金预算模式必须填写大于 0 的 budget_usdt")
        if leverage is not None and leverage.strip():
            lev_val = number(leverage, "杠杆倍数", positive=True)
            if lev_val > Decimal(125):
                raise ValueError("杠杆倍数不能超过 125")
            clean_leverage: str | None = str(lev_val)
        else:
            clean_leverage = None
        if not 50 <= warmup_bars <= 2000:
            raise ValueError("预热 K 线数量须在 50—2000 之间")

        instance_id = "inst_" + uuid.uuid4().hex[:12]
        catalog = load_cloud_catalog(self.store)
        version = StrategyVersion.create(version_id=f"ver_{uuid.uuid4().hex[:8]}", name=name, config=strategy, catalog=catalog)
        now = time.time()
        record: dict[str, object] = {
            "instance_id": instance_id,
            "env": env,
            "name": version.name,
            "instrument": inst,
            "bar": str(version.config["bar"]),
            "strategy": version.config,
            "version_id": version.version_id,
            "version_hash": version.version_hash,
            "margin_mode": margin_mode,
            "leverage": clean_leverage,
            "sizing_mode": sizing_mode,
            "budget_usdt": clean_budget,
            "warmup_bars": warmup_bars,
            "status": "idle",
            "position": None,
            "protection_algo_id": None,
            "last_candle_time": None,
            "last_signal": None,
            "last_error": "",
            "created_at": now,
            "updated_at": now,
        }
        await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, record, _scope(env))
        await self._audit(
            env,
            "instance_created",
            f"新建策略实例：{version.name}",
            f"合约 {inst} · 周期 {record['bar']} · 版本 {version.version_hash[:10]}",
            data={"instance_id": instance_id, "instrument": inst, "bar": record["bar"]},
        )
        return record

    def _effective_instance_equity(self, row: Mapping[str, object], total_eq: Decimal) -> Decimal:
        raw_budget = row.get("budget_usdt")
        if raw_budget not in (None, ""):
            budget = _decimal_or_zero(raw_budget)
            if budget > 0:
                return min(total_eq, budget)
        return total_eq

    async def update_instance_budget(
        self,
        env: Environment,
        instance_id: str,
        *,
        sizing_mode: Literal["account_equity", "fixed_budget"] = "account_equity",
        budget_usdt: str | None = None,
    ) -> dict[str, object]:
        async with self._locks[env]:
            row = self.get_instance(env, instance_id)
            if row is None:
                raise ValueError(f"策略实例不存在：{instance_id}")
            if sizing_mode not in ("account_equity", "fixed_budget"):
                raise ValueError(f"不支持的计仓模式：{sizing_mode}")
            clean_budget: str | None = None
            if budget_usdt is not None and budget_usdt.strip():
                clean_budget = str(number(budget_usdt, "本金预算 (USDT)", positive=True))
            if sizing_mode == "fixed_budget" and clean_budget is None:
                raise ValueError("固定本金预算模式必须填写大于 0 的 budget_usdt")
            row["sizing_mode"] = sizing_mode
            row["budget_usdt"] = clean_budget
            row["updated_at"] = time.time()
            await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, row, _scope(env))
            budget_desc = f"{clean_budget} U" if clean_budget else "全账户总权益"
            mode_desc = "固定本金预算（不复利）" if sizing_mode == "fixed_budget" else "动态权益复利"
            await self._audit(
                env,
                "instance_budget_updated",
                f"更新策略本金预算：{row['name']}",
                f"模式：{mode_desc} · 预算：{budget_desc}",
                data={"instance_id": instance_id, "sizing_mode": sizing_mode, "budget_usdt": clean_budget},
            )
            return row

    async def adopt_position(
        self,
        env: Environment,
        instance_id: str,
        *,
        instrument: str,
        side: Direction,
        size: Decimal,
        entry_price: Decimal,
    ) -> dict[str, object]:
        """将交易所现有手动持仓纳管到指定云端策略实例（不触发额外下单）。"""
        async with self._locks[env]:
            row = self.get_instance(env, instance_id)
            if row is None:
                raise ValueError(f"策略实例不存在：{instance_id}")
            inst = instrument_id(instrument)
            if str(row.get("instrument") or "").upper() != inst:
                raise ValueError(f"策略实例 {row.get('name') or instance_id} 监控合约为 {row.get('instrument')}，与 {inst} 不匹配")
            if size <= 0 or entry_price <= 0:
                raise ValueError("持仓张数与入场均价必须大于 0")
            stop_pct = Decimal("5")
            strat_raw = row.get("strategy")
            if isinstance(strat_raw, Mapping):
                raw_sl = strat_raw.get("stop_loss_pct") or strat_raw.get("stop_loss")
                if raw_sl not in (None, ""):
                    try:
                        parsed = Decimal(str(raw_sl))
                        if parsed > 0 and parsed < Decimal("50"):
                            stop_pct = parsed
                    except Exception:
                        pass
            if side == "long":
                stop_price = max(entry_price * (Decimal("1") - stop_pct / Decimal("100")), Decimal("0.0000001"))
            else:
                stop_price = entry_price * (Decimal("1") + stop_pct / Decimal("100"))
            pos = LivePosition(
                instrument=inst,
                direction=side,
                entry_price=entry_price,
                size=size,
                stop_price=stop_price,
                target_price=None,
                extreme_price=entry_price,
                opened_at=int(time.time() * 1000),
            )
            row["position"] = self._serialize_position(pos)
            row["updated_at"] = time.time()
            await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, row, _scope(env))
            await self._audit(
                env,
                "instance_position_adopted",
                f"纳管手动持仓：{row.get('name') or instance_id}",
                f"{inst} {side} {size} 张 @ {entry_price}",
                data={"instance_id": instance_id, "instrument": inst, "side": side, "size": str(size)},
            )
            return row

    async def clear_instance_position(self, env: Environment, instance_id: str) -> bool:
        """解除云端策略实例的持仓绑定（仅清除本地追踪，不平仓）。"""
        async with self._locks[env]:
            row = self.get_instance(env, instance_id)
            if row is None or row.get("position") is None:
                return False
            row["position"] = None
            row["updated_at"] = time.time()
            await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, row, _scope(env))
            await self._audit(
                env,
                "instance_position_unbound",
                f"解除策略持仓绑定：{row.get('name') or instance_id}",
                "已解除策略对当前持仓的跟随绑定（未触发交易所平仓）",
                data={"instance_id": instance_id},
            )
            return True

    async def delete_instance(self, env: Environment, instance_id: str) -> bool:
        async with self._locks[env]:
            row = self.get_instance(env, instance_id)
            if row is None:
                return False
            if row.get("status") in ACTIVE_STATUSES:
                raise ValueError("请先暂停或停止策略实例后再删除")
            self._runtimes.pop((env, instance_id), None)
            deleted = await asyncio.to_thread(self.store.delete_record, "exec_instance", instance_id, _scope(env))
            if deleted:
                await self._audit(env, "instance_deleted", "删除策略实例", f"已删除实例 {instance_id}")
            return deleted

    async def _ensure_spec(self, inst_id: str) -> dict[str, object]:
        spec = await asyncio.to_thread(self.store.get_instrument, inst_id)
        if spec is not None:
            return spec
        specs = await self.public_client.fetch_swap_instruments()
        if specs:
            await asyncio.to_thread(self.store.upsert_instruments, specs)
        spec = await asyncio.to_thread(self.store.get_instrument, inst_id)
        if spec is None:
            raise ValueError(f"未找到合约规格：{inst_id}")
        return spec

    async def _load_continuous_candles(self, inst_id: str, bar: str, limit: int) -> list[CandleRow]:
        now_ms = int(time.time() * 1000)
        begin_ms = shift(now_ms, bar, -(limit + 20))
        rows = await asyncio.to_thread(self.store.get_candles, inst_id, bar, begin_ms, now_ms)
        if len(rows) < min(limit, 50) or (
            len(rows) >= 2 and not all(contiguous(a[0], b[0], bar) for a, b in zip(rows[-min(len(rows), limit):], rows[-min(len(rows), limit) + 1:]))
        ):
            fetched = await self.public_client.fetch_candles_range(inst_id, bar, begin_ms, now_ms)
            if fetched:
                await asyncio.to_thread(self.store.upsert_candles, inst_id, bar, fetched, "okx")
            rows = await asyncio.to_thread(self.store.get_candles, inst_id, bar, begin_ms, now_ms)
        closed = [row for row in rows if row[8] == 1]
        if len(closed) < 2:
            raise ValueError(f"历史已收盘 K 线不足，无法启动策略（{inst_id} {bar}）")
        # 仅保留尾部最长连续片段，避免远古历史缺口阻断预热
        tail: list[CandleRow] = [closed[-1]]
        for idx in range(len(closed) - 2, -1, -1):
            if contiguous(closed[idx][0], tail[-1][0], bar):
                tail.append(closed[idx])
                if len(tail) >= limit:
                    break
            else:
                break
        tail.reverse()
        return tail

    def _serialize_position(self, pos: LivePosition | None) -> dict[str, object] | None:
        if pos is None:
            return None
        return {
            "instrument": pos.instrument,
            "direction": pos.direction,
            "entry_price": str(pos.entry_price),
            "size": str(pos.size),
            "stop_price": str(pos.stop_price),
            "target_price": str(pos.target_price) if pos.target_price is not None else None,
            "extreme_price": str(pos.extreme_price),
            "opened_at": pos.opened_at,
        }

    def _deserialize_position(self, raw: object) -> LivePosition | None:
        if not isinstance(raw, Mapping):
            return None
        return LivePosition(
            instrument=str(raw["instrument"]),
            direction="long" if raw["direction"] == "long" else "short",
            entry_price=number(raw["entry_price"], "入场价", positive=True),
            size=number(raw["size"], "持仓张数", positive=True),
            stop_price=number(raw["stop_price"], "止损价", positive=True),
            target_price=number(raw["target_price"], "止盈价", positive=True) if raw.get("target_price") else None,
            extreme_price=number(raw["extreme_price"], "极值价", positive=True),
            opened_at=int(str(raw["opened_at"])),
        )

    async def start_instance(self, env: Environment, instance_id: str) -> dict[str, object]:
        async with self._locks[env]:
            row = self.get_instance(env, instance_id)
            if row is None:
                raise ValueError(f"策略实例不存在：{instance_id}")
            if self.get_risk_policy(env).kill_switch:
                raise ValueError("全局一键急停已激活，请先解除急停后再启动策略")
            client = self.client_for(env)
            if not client.configured:
                raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")

            inst = str(row["instrument"])
            for other in self.list_instances(env):
                if other["instance_id"] != instance_id and other.get("instrument") == inst and other.get("status") in ACTIVE_STATUSES:
                    raise ValueError(f"合约 {inst} 在 {env} 环境已有运行中的策略实例（{other['instance_id']}），请先停止避免仓位冲突")

            row["status"] = "warming_up"
            row["last_error"] = ""
            row["updated_at"] = time.time()
            await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, row, _scope(env))

            try:
                await self._ensure_spec(inst)
                positions = await client.get_positions(inst)
                margin_mode = str(row.get("margin_mode") or "cross")
                exchange_pos = _extract_position_for_instrument(positions, inst, margin_mode)
                local_pos = self._deserialize_position(row.get("position"))
                if local_pos is None and exchange_pos is not None:
                    raise ValueError(
                        f"检测到交易所已有未受管持仓（{inst} {exchange_pos[0]} {exchange_pos[1]} 张），请先平仓或重置状态"
                    )

                lever = row.get("leverage")
                if isinstance(lever, str) and lever:
                    acct_cfg = await client.get_account_config()
                    if acct_cfg.get("posMode") == "long_short_mode":
                        await client.set_leverage(inst, lever, margin_mode, pos_side="long")
                        await client.set_leverage(inst, lever, margin_mode, pos_side="short")
                    else:
                        await client.set_leverage(inst, lever, margin_mode)

                strategy_raw = row.get("strategy")
                assert isinstance(strategy_raw, Mapping)
                catalog = await asyncio.to_thread(load_cloud_catalog, self.store)
                evaluator = LiveStrategyEvaluator(instance_id=instance_id, instrument=inst, strategy=strategy_raw, catalog=catalog)
                warmup_bars = int(str(row.get("warmup_bars") or 300))
                history = await self._load_continuous_candles(inst, evaluator.bar, warmup_bars)
                evaluator.warmup(history)
                self._runtimes[(env, instance_id)] = _RuntimeHolder(
                    evaluator=evaluator,
                    algo_id=str(row["protection_algo_id"]) if row.get("protection_algo_id") else None,
                )
                row["status"] = "running"
                row["last_candle_time"] = evaluator.last_candle_time
                row["updated_at"] = time.time()
                await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, row, _scope(env))
            except Exception as exc:
                row["status"] = "error_halted"
                row["last_error"] = str(exc)
                row["updated_at"] = time.time()
                await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, row, _scope(env))
                await self._audit(
                    env,
                    "instance_error",
                    f"策略启动失败：{row['name']}",
                    str(exc),
                    level="critical",
                    data={"instance_id": instance_id, "instrument": inst},
                    push_telegram=True,
                )
                raise

            await self._audit(
                env,
                "instance_started",
                f"策略已启动：{row['name']}",
                f"合约 {inst} · 周期 {row['bar']} · 已预热 {len(history)} 根已收盘 K 线",
                data={"instance_id": instance_id, "instrument": inst, "last_candle_time": row["last_candle_time"]},
                push_telegram=True,
            )
            return row

    async def transition_instance(
        self,
        env: Environment,
        instance_id: str,
        action: Literal["pause", "resume", "stop", "reduce_only", "reset"],
    ) -> dict[str, object]:
        if action == "resume":
            return await self.start_instance(env, instance_id)
        async with self._locks[env]:
            row = self.get_instance(env, instance_id)
            if row is None:
                raise ValueError(f"策略实例不存在：{instance_id}")
            target_map: dict[str, InstanceStatus] = {
                "pause": "paused",
                "stop": "stopped",
                "reduce_only": "reduce_only",
                "reset": "idle",
            }
            row["status"] = target_map[action]
            if action == "reset":
                row["last_error"] = ""
            row["updated_at"] = time.time()
            if action in ("pause", "stop", "reset"):
                self._runtimes.pop((env, instance_id), None)
            await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, row, _scope(env))
            await self._audit(
                env,
                f"instance_{action}",
                f"策略状态变更：{row['name']}",
                f"实例 {instance_id} 已切换为 {row['status']}",
                data={"instance_id": instance_id, "status": row["status"]},
            )
            return row

    # ------------------------------------------------------------------
    # 单根收盘 K 线推进与信号执行
    # ------------------------------------------------------------------

    async def _ensure_runtime(self, env: Environment, row: Mapping[str, object]) -> _RuntimeHolder:
        instance_id = str(row["instance_id"])
        holder = self._runtimes.get((env, instance_id))
        if holder is not None:
            return holder
        inst = str(row["instrument"])
        strategy_raw = row.get("strategy")
        assert isinstance(strategy_raw, Mapping)
        catalog = await asyncio.to_thread(load_cloud_catalog, self.store)
        evaluator = LiveStrategyEvaluator(instance_id=instance_id, instrument=inst, strategy=strategy_raw, catalog=catalog)
        warmup_bars = int(str(row.get("warmup_bars") or 300))
        history = await self._load_continuous_candles(inst, evaluator.bar, warmup_bars)
        last_ts = row.get("last_candle_time")
        if isinstance(last_ts, int):
            warmup_rows = [item for item in history if item[0] <= last_ts]
            if warmup_rows:
                evaluator.warmup(warmup_rows)
            else:
                evaluator.warmup(history)
        else:
            evaluator.warmup(history)
        holder = _RuntimeHolder(
            evaluator=evaluator,
            algo_id=str(row["protection_algo_id"]) if row.get("protection_algo_id") else None,
        )
        self._runtimes[(env, instance_id)] = holder
        return holder

    async def step_instance(
        self,
        env: Environment,
        instance_id: str,
        *,
        closed_candles: list[CandleRow] | None = None,
    ) -> dict[str, object]:
        """推进指定策略实例的新收盘 K 线并执行产生的交易意图。"""
        async with self._locks[env]:
            row = self.get_instance(env, instance_id)
            if row is None:
                raise ValueError(f"策略实例不存在：{instance_id}")
            status = str(row.get("status") or "idle")
            if status not in ("running", "reduce_only"):
                return {"instance_id": instance_id, "status": status, "processed_bars": 0, "actions": []}

            holder = await self._ensure_runtime(env, row)
            evaluator = holder.evaluator
            inst = str(row["instrument"])
            bar = evaluator.bar
            spec = await self._ensure_spec(inst)

            if closed_candles is None:
                now_ms = int(time.time() * 1000)
                last_ts = evaluator.last_candle_time
                begin_ms = shift(last_ts, bar, 1) if last_ts is not None else shift(now_ms, bar, -5)
                fetched = await self.public_client.fetch_candles_range(inst, bar, begin_ms, now_ms, max_pages=5)
                if fetched:
                    await asyncio.to_thread(self.store.upsert_candles, inst, bar, fetched, "okx")
                new_rows = [item for item in fetched if item[8] == 1 and (last_ts is None or item[0] > last_ts)]
            else:
                last_ts = evaluator.last_candle_time
                new_rows = [item for item in closed_candles if item[8] == 1 and (last_ts is None or item[0] > last_ts)]

            if not new_rows:
                return {"instance_id": instance_id, "status": status, "processed_bars": 0, "actions": []}

            client = self.client_for(env)
            balance = await client.get_balance()
            equity = _decimal_or_zero(balance.get("totalEq") or balance.get("availEq") or "0")
            effective_equity = self._effective_instance_equity(row, equity)
            actions_taken: list[dict[str, object]] = []
            processed = 0

            for candle_row in new_rows:
                local_pos = self._deserialize_position(row.get("position"))
                try:
                    snap = evaluator.on_closed_candle(candle_row, position=local_pos, equity=effective_equity, spec=spec)
                except CandleGapError as exc:
                    row["status"] = "error_halted"
                    row["last_error"] = str(exc)
                    row["updated_at"] = time.time()
                    await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, row, _scope(env))
                    await self._audit(
                        env,
                        "candle_gap",
                        f"K 线缺口暂停策略：{row['name']}",
                        str(exc),
                        level="critical",
                        data={"instance_id": instance_id, "instrument": inst},
                        push_telegram=True,
                    )
                    break

                processed += 1
                row["last_candle_time"] = snap.candle_time
                row["last_signal"] = {
                    "candle_time": snap.candle_time,
                    "long_signal": snap.long_signal,
                    "short_signal": snap.short_signal,
                    "long_exit": snap.long_exit_signal,
                    "short_exit": snap.short_exit_signal,
                    "atr": str(snap.atr_value) if snap.atr_value is not None else None,
                }

                # 更新本地极值（即使没有新意图也要保留最新极值用于后续移动止损计算）
                if local_pos is not None and snap.updated_extreme is not None:
                    local_pos = LivePosition(
                        instrument=local_pos.instrument,
                        direction=local_pos.direction,
                        entry_price=local_pos.entry_price,
                        size=local_pos.size,
                        stop_price=local_pos.stop_price,
                        target_price=local_pos.target_price,
                        extreme_price=snap.updated_extreme,
                        opened_at=local_pos.opened_at,
                    )
                    row["position"] = self._serialize_position(local_pos)

                for intent in snap.intents:
                    # 幂等检查：相同 (instance_id, bar, candle_time, action) 只处理一次
                    existing_sig = await asyncio.to_thread(
                        self.store.get_record, "exec_signal", intent.idempotency_key, _scope(env)
                    )
                    if existing_sig is not None:
                        continue
                    await asyncio.to_thread(
                        self.store.put_record,
                        "exec_signal",
                        intent.idempotency_key,
                        {"status": "processing", "time": time.time(), "action": intent.action, "candle_time": intent.candle_time},
                        _scope(env),
                    )
                    result = await self._handle_intent(env, row, holder, intent, spec)
                    await asyncio.to_thread(
                        self.store.put_record,
                        "exec_signal",
                        intent.idempotency_key,
                        {"status": result.get("status", "done"), "time": time.time(), "result": json_safe(result)},
                        _scope(env),
                    )
                    actions_taken.append(result)
                    if row.get("status") == "error_halted":
                        break

                row["updated_at"] = time.time()
                await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, row, _scope(env))
                if row.get("status") == "error_halted":
                    break

            return {
                "instance_id": instance_id,
                "status": row["status"],
                "processed_bars": processed,
                "actions": actions_taken,
            }

    async def _handle_intent(
        self,
        env: Environment,
        row: dict[str, object],
        holder: _RuntimeHolder,
        intent: OrderIntent,
        spec: Mapping[str, object],
    ) -> dict[str, object]:
        inst = intent.instrument
        margin_mode = "isolated" if row.get("margin_mode") == "isolated" else "cross"
        tick_sz = spec.get("tickSz", "0.1")
        local_pos = self._deserialize_position(row.get("position"))

        if intent.action == "update_trailing_stop":
            if local_pos is None or intent.stop_price is None:
                return {"action": intent.action, "status": "skipped", "reason": "无持仓或止损价缺失"}
            aligned_stop = _round_tick(intent.stop_price, tick_sz)
            return await self._update_exchange_stop(env, row, holder, local_pos, aligned_stop)

        if intent.action in ("close_long", "close_short"):
            if local_pos is None:
                return {"action": intent.action, "status": "skipped", "reason": "当前已空仓"}
            return await self._close_instance_position(env, row, holder, local_pos, reason=intent.reason)

        if intent.action in ("reverse_to_long", "reverse_to_short"):
            if local_pos is not None:
                close_res = await self._close_instance_position(env, row, holder, local_pos, reason="reverse_close")
                if close_res.get("status") not in ("filled", "live"):
                    return {"action": intent.action, "status": "blocked", "reason": "反向平仓未确认完成，取消反手开仓", "close": close_res}
            if row.get("status") == "reduce_only":
                return {"action": intent.action, "status": "blocked", "reason": "实例处于仅平仓模式，已完成平仓但禁止反手开仓"}
            target_dir: Direction = "long" if intent.action == "reverse_to_long" else "short"
            return await self._open_instance_position(env, row, holder, intent, target_dir, margin_mode, spec)

        # open_long / open_short
        if row.get("status") == "reduce_only":
            return {"action": intent.action, "status": "blocked", "reason": "实例处于仅平仓模式，禁止新开仓"}
        target_dir = "long" if intent.action == "open_long" else "short"
        return await self._open_instance_position(env, row, holder, intent, target_dir, margin_mode, spec)

    async def _cancel_instance_protection(self, env: Environment, row: dict[str, object], holder: _RuntimeHolder) -> None:
        algo_id = holder.algo_id or (str(row["protection_algo_id"]) if row.get("protection_algo_id") else None)
        if not algo_id:
            return
        try:
            await self.client_for(env).cancel_algo_orders([{"instId": str(row["instrument"]), "algoId": algo_id}])
        except Exception as exc:
            logger.debug("撤销旧保护单 %s 失败（可能已触发或已撤销）：%s", algo_id, exc)
        holder.algo_id = None
        row["protection_algo_id"] = None

    async def _close_instance_position(
        self,
        env: Environment,
        row: dict[str, object],
        holder: _RuntimeHolder,
        local_pos: LivePosition,
        *,
        reason: str,
    ) -> dict[str, object]:
        margin_mode = "isolated" if row.get("margin_mode") == "isolated" else "cross"
        await self._cancel_instance_protection(env, row, holder)
        draft = OrderDraft(
            instrument=local_pos.instrument,
            action="close",
            direction=local_pos.direction,
            order_type="market",
            size=str(local_pos.size),
            margin=margin_mode,
            reason=reason,
            source="strategy",
        )
        res = await self._execute_order_unlocked(env, draft, source="strategy", reason=reason)
        if res.get("status") in ("filled", "live"):
            row["position"] = None
            row["protection_algo_id"] = None
            holder.algo_id = None
        return res

    async def _open_instance_position(
        self,
        env: Environment,
        row: dict[str, object],
        holder: _RuntimeHolder,
        intent: OrderIntent,
        direction: Direction,
        margin_mode: Literal["cross", "isolated"],
        spec: Mapping[str, object],
    ) -> dict[str, object]:
        client = self.client_for(env)
        ticker = await client.get_ticker(intent.instrument)
        live_price = number(ticker.get("last") or intent.reference_price, "最新价", positive=True)
        balance = await client.get_balance()
        equity = _decimal_or_zero(balance.get("totalEq") or balance.get("availEq") or "0")
        effective_equity = self._effective_instance_equity(row, equity)

        plan = holder.evaluator.plan_entry(direction, live_price, effective_equity, spec)
        if plan is None:
            return {"action": intent.action, "status": "skipped", "reason": "计算张数低于最小下单量或 ATR 未就绪"}

        # 若设置了本金预算，严格按 本金 × 杠杆 钳制最大名义仓位，防止实际保证金超出 budget_usdt
        raw_budget = row.get("budget_usdt")
        if raw_budget not in (None, "") and _decimal_or_zero(raw_budget) > 0:
            strat_raw = row.get("strategy")
            strat_lev = (
                _decimal_or_zero(strat_raw.get("max_leverage"))
                if isinstance(strat_raw, Mapping)
                else Decimal(0)
            )
            eff_lev = _decimal_or_zero(row.get("leverage")) or strat_lev or Decimal(1)
            max_notional = effective_equity * eff_lev
            if contracts_to_notional(plan.size, live_price, spec) > max_notional:
                try:
                    capped_sz = notional_to_contracts(max_notional, live_price, spec)
                except ValueError:
                    return {"action": intent.action, "status": "skipped", "reason": f"本金预算 {raw_budget} U 折算张数低于最小下单量"}
                plan = EntryPlan(
                    direction=plan.direction,
                    entry_price=plan.entry_price,
                    stop_price=plan.stop_price,
                    target_price=plan.target_price,
                    size=capped_sz,
                )

        tick_sz = spec.get("tickSz", "0.1")
        sl_price = _round_tick(plan.stop_price, tick_sz)
        tp_price = _round_tick(plan.target_price, tick_sz) if plan.target_price is not None else None
        # 防止四舍五入后止损价与入场价冲突
        if (direction == "long" and sl_price >= live_price) or (direction == "short" and sl_price <= live_price):
            return {"action": intent.action, "status": "skipped", "reason": "对齐 tick 后止损价与最新价冲突"}
        if tp_price is not None and ((direction == "long" and tp_price <= live_price) or (direction == "short" and tp_price >= live_price)):
            tp_price = None

        draft = OrderDraft(
            instrument=intent.instrument,
            action="open",
            direction=direction,
            order_type="market",
            size=str(plan.size),
            margin=margin_mode,
            stop_loss=str(sl_price),
            take_profit=str(tp_price) if tp_price is not None else "",
            reason=intent.reason,
            source="strategy",
        )
        lev = _decimal_or_zero(row.get("leverage")) or None
        res = await self._execute_order_unlocked(env, draft, source="strategy", reason=intent.reason, leverage=lev)

        if res.get("status") not in ("filled", "live"):
            return res

        # 核实交易所保护单是否成功挂设；若主单成交但附带止损失败，则补挂独立止损单，仍失败则保护性平仓
        fill_px = _decimal_or_zero(res.get("avg_price")) or live_price
        algo_id = str(res.get("protection_algo_id") or "")
        if not algo_id and self.get_risk_policy(env).require_stop_loss:
            algo_id = await self._fallback_place_stop(env, intent.instrument, direction, plan.size, margin_mode, sl_price, tp_price)
            if not algo_id:
                row["status"] = "error_halted"
                row["last_error"] = "开仓成交但止损保护单创建失败，已触发保护性紧急平仓"
                emergency_close = OrderDraft(
                    instrument=intent.instrument,
                    action="close",
                    direction=direction,
                    order_type="market",
                    size=str(plan.size),
                    margin=margin_mode,
                    reason="止损单挂设失败保护平仓",
                    source="emergency",
                )
                await self._execute_order_unlocked(env, emergency_close, source="emergency", reason="止损单挂设失败保护平仓")
                await self._audit(
                    env,
                    "protection_failed_emergency_close",
                    f"止损挂设失败，已保护性平仓：{intent.instrument}",
                    "主订单成交后未能建立交易所硬止损，已执行市价保护平仓并停机等待排查",
                    level="critical",
                    data={"instance_id": row["instance_id"], "instrument": intent.instrument},
                    push_telegram=True,
                )
                return {"action": intent.action, "status": "emergency_closed", "reason": row["last_error"]}

        new_pos = LivePosition(
            instrument=intent.instrument,
            direction=direction,
            entry_price=fill_px,
            size=plan.size,
            stop_price=sl_price,
            target_price=tp_price,
            extreme_price=fill_px,
            opened_at=intent.candle_time,
        )
        row["position"] = self._serialize_position(new_pos)
        row["protection_algo_id"] = algo_id or None
        holder.algo_id = algo_id or None
        return res

    async def _fallback_place_stop(
        self,
        env: Environment,
        inst_id: str,
        direction: Direction,
        size: Decimal,
        margin_mode: str,
        sl_price: Decimal,
        tp_price: Decimal | None,
    ) -> str:
        client = self.client_for(env)
        try:
            acct = await client.get_account_config()
            body: dict[str, object] = {
                "instId": inst_id,
                "tdMode": margin_mode,
                "side": "sell" if direction == "long" else "buy",
                "ordType": "oco" if tp_price is not None else "conditional",
                "sz": str(size),
                "slTriggerPx": str(sl_price),
                "slOrdPx": "-1",
                "slTriggerPxType": "last",
            }
            if tp_price is not None:
                body.update(tpTriggerPx=str(tp_price), tpOrdPx="-1", tpTriggerPxType="last")
            if acct.get("posMode") == "long_short_mode":
                body["posSide"] = direction
            else:
                body["reduceOnly"] = True
            resp = await client.place_algo_order(body)
            return str(resp.get("algoId") or "")
        except Exception as exc:
            logger.warning("补挂独立止损单失败 (%s %s)：%s", env, inst_id, exc)
            return ""

    async def _update_exchange_stop(
        self,
        env: Environment,
        row: dict[str, object],
        holder: _RuntimeHolder,
        local_pos: LivePosition,
        new_stop: Decimal,
    ) -> dict[str, object]:
        client = self.client_for(env)
        algo_id = holder.algo_id or (str(row["protection_algo_id"]) if row.get("protection_algo_id") else "")
        try:
            if algo_id:
                await client.amend_algo_order({
                    "instId": local_pos.instrument,
                    "algoId": algo_id,
                    "newSlTriggerPx": str(new_stop),
                    "newSlOrdPx": "-1",
                })
            else:
                margin_mode = "isolated" if row.get("margin_mode") == "isolated" else "cross"
                algo_id = await self._fallback_place_stop(
                    env, local_pos.instrument, local_pos.direction, local_pos.size, margin_mode, new_stop, local_pos.target_price
                )
                holder.algo_id = algo_id or None
                row["protection_algo_id"] = algo_id or None
        except Exception as exc:
            await self._audit(
                env,
                "trailing_stop_failed",
                f"移动止损改单失败：{local_pos.instrument}",
                str(exc),
                level="warning",
                data={"instance_id": row["instance_id"], "new_stop": str(new_stop)},
                push_telegram=True,
            )
            return {"action": "update_trailing_stop", "status": "failed", "error": str(exc)}

        updated_pos = LivePosition(
            instrument=local_pos.instrument,
            direction=local_pos.direction,
            entry_price=local_pos.entry_price,
            size=local_pos.size,
            stop_price=new_stop,
            target_price=local_pos.target_price,
            extreme_price=local_pos.extreme_price,
            opened_at=local_pos.opened_at,
        )
        row["position"] = self._serialize_position(updated_pos)
        await self._audit(
            env,
            "trailing_stop_updated",
            f"移动止损已更新：{local_pos.instrument}",
            f"止损价 {local_pos.stop_price} → {new_stop}",
            data={"instance_id": row["instance_id"], "algo_id": algo_id, "new_stop": str(new_stop)},
        )
        return {"action": "update_trailing_stop", "status": "updated", "stop_price": str(new_stop), "algo_id": algo_id}

    # ------------------------------------------------------------------
    # 统一受控下单与对账（供策略、桌面控制台及 AI 工具共用）
    # ------------------------------------------------------------------

    async def execute_order(
        self,
        env: Environment,
        draft: OrderDraft,
        *,
        source: ExecutionSource = "manual",
        reason: str = "",
        client_id: str | None = None,
        leverage: Decimal | None = None,
    ) -> dict[str, object]:
        async with self._locks[env]:
            return await self._execute_order_unlocked(
                env,
                draft,
                source=source,
                reason=reason,
                client_id=client_id,
                leverage=leverage,
            )

    async def _execute_order_unlocked(
        self,
        env: Environment,
        draft: OrderDraft,
        *,
        source: ExecutionSource,
        reason: str = "",
        client_id: str | None = None,
        leverage: Decimal | None = None,
    ) -> dict[str, object]:
        client = self.client_for(env)
        if not client.configured:
            raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")

        inst = instrument_id(draft.instrument)
        # 1. 未决单防重检查
        existing_orders = await asyncio.to_thread(self.store.list_records, "exec_order", _scope(env), 200)
        for key, item in existing_orders:
            if item.get("instrument") == inst and item.get("status") in ("submitting", "unknown"):
                raise ValueError(f"合约 {inst} 存在待对账订单（{key}），请先完成对账")

        cid = client_id or ("cp" + uuid.uuid4().hex[:26])
        if await asyncio.to_thread(self.store.get_record, "exec_order", cid, _scope(env)) is not None:
            raise ValueError(f"客户端订单号 {cid} 已存在，拒绝重复提交")

        # 2. 拉取实时账户、持仓、规格与行情快照
        spec = await self._ensure_spec(inst)
        acct_cfg = await client.get_account_config()
        balance = await client.get_balance()
        positions = await client.get_positions()
        ticker = await client.get_ticker(inst)

        now = time.time()
        live_price = number(ticker.get("last") or ticker.get("markPx"), "行情价", positive=True)
        unit = number(spec["ctVal"], positive=True) * number(spec.get("ctMult") or "1", positive=True)
        order_size = number(draft.size, "合约张数", positive=True)
        notional = order_size * unit * live_price
        equity = _decimal_or_zero(balance.get("totalEq") or balance.get("availEq") or "0")
        total_notional = sum(
            (abs(_decimal_or_zero(p.get("notionalUsd"))) for p in positions if _decimal_or_zero(p.get("pos")) != 0),
            Decimal(0),
        )
        daily_pnl = _decimal_or_zero(balance.get("upl") or "0")

        # 3. 统一风控闸门校验
        policy = self.get_risk_policy(env)
        order_ctx = RiskOrderContext(
            instrument=inst,
            is_reduce_only=draft.action == "close",
            notional_usdt=notional,
            has_stop_loss=bool(draft.stop_loss),
            leverage=leverage,
        )
        risk_snap = RiskAccountSnapshot(
            equity_usdt=equity,
            daily_pnl_usdt=daily_pnl,
            total_notional_usdt=total_notional,
            consecutive_losses=0,
            quote_age_seconds=0.0,
            account_age_seconds=0.0,
        )
        decision: RiskDecision = evaluate_risk(policy, order_ctx, risk_snap, source=source)
        if not decision.allowed:
            if decision.trigger_reduce_only and not policy.reduce_only:
                degraded = replace(policy, reduce_only=True)
                await asyncio.to_thread(self.store.put_record, "exec_risk_policy", "default", degraded.to_dict(), _scope(env))
            await self._audit(
                env,
                "risk_rejected",
                f"风控拦截：{inst} ({decision.code})",
                decision.reason,
                level="warning",
                data={"source": source, "draft": draft.to_dict(), "code": decision.code},
                push_telegram=decision.trigger_reduce_only,
            )
            return {
                "status": "rejected_by_risk",
                "code": decision.code,
                "reason": decision.reason,
                "client_id": cid,
            }

        # 4. 构造并校验 OKX 精准下单载荷
        account_obj = {
            "time": now,
            "posMode": acct_cfg.get("posMode"),
            "acctLv": acct_cfg.get("acctLv"),
        }
        quote_obj = {"source": "okx", "time": now, "price": str(live_price)}
        payload = draft.payload(spec, account_obj, positions, quote_obj, now, cid, paper=False)

        # 5. 先持久化本地状态再发送 OKX，防止超时重发
        order_row: dict[str, object] = {
            "client_id": cid,
            "env": env,
            "instrument": inst,
            "source": source,
            "reason": reason or draft.reason,
            "draft": draft.to_dict(),
            "payload": payload,
            "status": "submitting",
            "order_id": "",
            "avg_price": "",
            "filled_size": "0",
            "protection_algo_id": "",
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        await asyncio.to_thread(self.store.put_record, "exec_order", cid, order_row, _scope(env))

        try:
            resp = await client.place_order(payload)
            order_row["order_id"] = str(resp.get("ordId") or "")
            order_row["status"] = "live"
            order_row["updated_at"] = time.time()
            await asyncio.to_thread(self.store.put_record, "exec_order", cid, order_row, _scope(env))
        except OkxApiError as exc:
            order_row["status"] = "unknown" if exc.uncertain else "failed"
            order_row["error"] = str(exc)
            order_row["updated_at"] = time.time()
            await asyncio.to_thread(self.store.put_record, "exec_order", cid, order_row, _scope(env))
            await self._audit(
                env,
                "order_uncertain" if exc.uncertain else "order_failed",
                f"下单{'状态未知待对账' if exc.uncertain else '失败'}：{inst}",
                str(exc),
                level="critical" if exc.uncertain else "warning",
                data={"client_id": cid, "source": source, "code": exc.code},
                push_telegram=True,
            )
            return order_row

        # 6. 立即查询一次交易所状态核实成交均价与附带止损单 ID
        reconciled = await self._reconcile_single_order(env, cid, order_row)
        exec_price = reconciled.get("avg_price") or live_price
        try:
            exec_price_str = f"{number(exec_price):,.2f}"
        except ValueError:
            exec_price_str = str(exec_price)
        try:
            actual_notional = contracts_to_notional(draft.size, exec_price, spec)
            notional_str = format_notional_u(actual_notional)
        except ValueError:
            notional_str = format_notional_u(notional)
        dir_cn = "做多" if draft.direction == "long" else "做空"
        await self._audit(
            env,
            "order_executed",
            f"{'开仓' if draft.action == 'open' else '平仓'}订单已提交：{inst}",
            f"来源={source} · 方向={dir_cn} · 名义仓位={notional_str} · 状态={reconciled['status']} · 均价={exec_price_str}",
            level="info",
            data={
                "client_id": cid,
                "order_id": reconciled.get("order_id"),
                "status": reconciled.get("status"),
                "notional_usdt": str(notional),
                "protection_algo_id": reconciled.get("protection_algo_id"),
            },
            push_telegram=True,
        )
        return reconciled

    async def _reconcile_single_order(self, env: Environment, cid: str, row: dict[str, object]) -> dict[str, object]:
        client = self.client_for(env)
        inst = str(row["instrument"])
        try:
            remote = await client.get_order(inst, cl_ord_id=cid, ord_id=str(row.get("order_id") or "") or None)
        except OkxApiError as exc:
            if row.get("status") in ("submitting", "unknown"):
                row["status"] = "unknown"
                row["error"] = f"对账查询异常（不重发）：{exc}"
                row["updated_at"] = time.time()
                await asyncio.to_thread(self.store.put_record, "exec_order", cid, row, _scope(env))
            return row

        if remote is None:
            if row.get("status") in ("submitting", "unknown"):
                row["status"] = "unknown"
                row["error"] = "交易所暂未查到订单记录（不自动重发，请继续对账）"
                row["updated_at"] = time.time()
                await asyncio.to_thread(self.store.put_record, "exec_order", cid, row, _scope(env))
            return row

        row["order_id"] = str(remote.get("ordId") or row.get("order_id") or "")
        row["status"] = str(remote.get("state") or row.get("status") or "unknown")
        row["avg_price"] = str(remote.get("avgPx") or "")
        row["filled_size"] = str(remote.get("accFillSz") or "0")
        row["error"] = ""
        attached = remote.get("attachAlgoOrds")
        if isinstance(attached, list):
            for item in attached:
                if isinstance(item, Mapping):
                    algo = item.get("algoId") or item.get("attachAlgoId")
                    if algo and item.get("failCode") in (None, "", "0"):
                        row["protection_algo_id"] = str(algo)
                        break
        row["updated_at"] = time.time()
        await asyncio.to_thread(self.store.put_record, "exec_order", cid, row, _scope(env))
        return row

    async def reconcile_env(self, env: Environment) -> dict[str, object]:
        """全量对账指定环境的待确认订单与策略实例持仓镜像。"""
        async with self._locks[env]:
            client = self.client_for(env)
            if not client.configured:
                return {"env": env, "configured": False, "orders_checked": 0, "instances_checked": 0, "anomalies": []}

            orders_checked = 0
            for cid, order_row in await asyncio.to_thread(self.store.list_records, "exec_order", _scope(env), 200):
                if order_row.get("status") in ("submitting", "unknown", "live", "partially_filled"):
                    await self._reconcile_single_order(env, cid, order_row)
                    orders_checked += 1

            positions = await client.get_positions()
            anomalies: list[str] = []
            instances_checked = 0
            for instance_id, inst_row in await asyncio.to_thread(self.store.list_records, "exec_instance", _scope(env), 200):
                if inst_row.get("status") not in ("running", "reduce_only", "paused"):
                    continue
                instances_checked += 1
                inst = str(inst_row["instrument"])
                margin = str(inst_row.get("margin_mode") or "cross")
                local_pos = self._deserialize_position(inst_row.get("position"))
                exchange_pos = _extract_position_for_instrument(positions, inst, margin)

                if local_pos is not None and exchange_pos is None:
                    # 交易所侧已平仓（如硬止损/止盈已触发或用户手动平仓）
                    holder = self._runtimes.get((env, instance_id))
                    if holder is not None:
                        await self._cancel_instance_protection(env, inst_row, holder)
                    inst_row["position"] = None
                    inst_row["protection_algo_id"] = None
                    inst_row["updated_at"] = time.time()
                    await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, inst_row, _scope(env))
                    msg = f"策略 {inst_row['name']} ({inst}) 持仓已在交易所侧归零（可能触发止盈止损或手动平仓），本地状态已同步"
                    anomalies.append(msg)
                    await self._audit(
                        env,
                        "reconcile_external_close",
                        f"对账同步外部平仓：{inst}",
                        msg,
                        level="warning",
                        data={"instance_id": instance_id, "instrument": inst},
                        push_telegram=True,
                    )
                elif local_pos is None and exchange_pos is not None:
                    inst_row["status"] = "error_halted"
                    spec_row = await asyncio.to_thread(self.store.get_instrument, inst)
                    phantom_u = ""
                    if spec_row is not None and exchange_pos[2] > 0:
                        try:
                            phantom_u = f"（名义约 {format_notional_u(contracts_to_notional(exchange_pos[1], exchange_pos[2], spec_row))}）"
                        except ValueError:
                            phantom_u = ""
                    inst_row["last_error"] = f"对账发现未受管持仓：{inst} {exchange_pos[0]} {phantom_u or f'{exchange_pos[1]} 张'}"
                    inst_row["updated_at"] = time.time()
                    await asyncio.to_thread(self.store.put_record, "exec_instance", instance_id, inst_row, _scope(env))
                    anomalies.append(str(inst_row["last_error"]))
                    await self._audit(
                        env,
                        "reconcile_phantom_position",
                        f"对账告警：发现未受管持仓 {inst}",
                        str(inst_row["last_error"]),
                        level="critical",
                        data={"instance_id": instance_id, "instrument": inst},
                        push_telegram=True,
                    )

            return {
                "env": env,
                "configured": True,
                "orders_checked": orders_checked,
                "instances_checked": instances_checked,
                "anomalies": anomalies,
            }

    async def status_summary(self, env: Environment) -> dict[str, object]:
        client = self.client_for(env)
        policy = self.get_risk_policy(env)
        instances = await asyncio.to_thread(self.list_instances, env)
        account_summary: dict[str, object] | None = None
        if client.configured:
            try:
                bal = await client.get_balance()
                pos = await client.get_positions()
                acct_cfg = await client.get_account_config()
                active_pos = [p for p in pos if _decimal_or_zero(p.get("pos")) != 0]
                total_eq, avail_eq, upl = account_balance_metrics(bal)
                if time.time() - self._last_equity_snapshot[env] >= 300:
                    await asyncio.to_thread(self._record_equity_snapshot, env, bal)
                account_summary = {
                    "pos_mode": acct_cfg.get("posMode"),
                    "total_eq": str(total_eq) if total_eq is not None else bal.get("totalEq"),
                    "avail_eq": str(avail_eq) if avail_eq is not None else bal.get("availEq"),
                    "upl": str(upl) if upl is not None else bal.get("upl"),
                    "open_positions": active_pos,
                }
            except Exception as exc:
                account_summary = {"error": str(exc)}
        return {
            "env": env,
            "configured": client.configured,
            "telegram_enabled": self.notifier.telegram_enabled,
            "risk_policy": policy.to_dict(),
            "instance_counts": {
                "total": len(instances),
                "running": sum(1 for item in instances if item.get("status") == "running"),
                "reduce_only": sum(1 for item in instances if item.get("status") == "reduce_only"),
                "error_halted": sum(1 for item in instances if item.get("status") == "error_halted"),
            },
            "account": account_summary,
        }

    def list_orders(self, env: Environment, limit: int = 50) -> list[dict[str, object]]:
        rows = self.store.list_records("exec_order", _scope(env), limit)
        return [dict(body, client_id=key) for key, body in rows]

    def list_audit_logs(self, env: Environment, limit: int = 100) -> list[dict[str, object]]:
        rows = self.store.list_records("exec_audit", _scope(env), limit)
        return [dict(body, id=key) for key, body in rows]

    # ------------------------------------------------------------------
    # 客户端免代理统一私有代理接口（账户/杠杆/撤单/算法单/历史成交）
    # ------------------------------------------------------------------

    async def account_snapshot(self, env: Environment) -> dict[str, object]:
        client = self.client_for(env)
        now = time.time()
        if not client.configured:
            return {
                "env": env,
                "configured": False,
                "time": 0.0,
                "account": {},
                "balance": {},
                "positions": [],
                "pending_orders": [],
                "algos": [],
                "error": f"服务端尚未配置 {env} 环境的 OKX API 凭据",
            }
        try:
            acct_cfg = await client.get_account_config()
            balance = await client.get_balance()
            positions = await client.get_positions()
            pending_orders = await client.get_pending_orders()
            cond_algos = await client.get_pending_algos(ord_type="conditional")
            oco_algos = await client.get_pending_algos(ord_type="oco")
            if now - self._last_equity_snapshot[env] >= 300:
                await asyncio.to_thread(self._record_equity_snapshot, env, balance, now=now)
            return {
                "env": env,
                "configured": True,
                "time": now,
                "account": dict(acct_cfg, time=now),
                "balance": balance,
                "positions": positions,
                "pending_orders": pending_orders,
                "algos": [*cond_algos, *oco_algos],
                "error": "",
            }
        except Exception as exc:
            return {
                "env": env,
                "configured": True,
                "time": 0.0,
                "account": {},
                "balance": {},
                "positions": [],
                "pending_orders": [],
                "algos": [],
                "error": str(exc),
            }

    async def get_leverage(self, env: Environment, inst_id: str, margin_mode: str = "cross") -> dict[str, object]:
        client = self.client_for(env)
        if not client.configured:
            raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")
        inst = instrument_id(inst_id)
        mode = "isolated" if margin_mode == "isolated" else "cross"
        rows = await client.get_leverage_info(inst, mode)
        return {"env": env, "instrument": inst, "margin_mode": mode, "items": rows}

    async def cancel_order(
        self,
        env: Environment,
        inst_id: str,
        ord_id: str,
        *,
        source: ExecutionSource = "manual",
    ) -> dict[str, object]:
        async with self._locks[env]:
            policy = self.get_risk_policy(env)
            if policy.kill_switch and source != "emergency":
                raise ValueError("全局一键急停已激活，拒绝撤单请求")
            client = self.client_for(env)
            if not client.configured:
                raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")
            inst = instrument_id(inst_id)
            clean_ord_id = ord_id.strip()
            if not clean_ord_id:
                raise ValueError("缺少订单编号 ordId")
            resp = await client.cancel_order(inst, ord_id=clean_ord_id)
            await self._audit(
                env,
                "order_canceled",
                f"撤销挂单：{inst}",
                f"来源={source} · ordId={clean_ord_id}",
                data={"source": source, "instrument": inst, "order_id": clean_ord_id},
            )
            return {"status": "canceled", "instrument": inst, "order_id": clean_ord_id, "result": resp}

    async def set_leverage(
        self,
        env: Environment,
        inst_id: str,
        lever: str,
        margin_mode: Literal["cross", "isolated"] = "cross",
        *,
        source: ExecutionSource = "manual",
    ) -> dict[str, object]:
        async with self._locks[env]:
            policy = self.get_risk_policy(env)
            if policy.kill_switch:
                raise ValueError("全局一键急停已激活，拒绝调整杠杆")
            lev_val = number(lever, "杠杆倍数", positive=True)
            if lev_val > Decimal(125):
                raise ValueError("杠杆倍数不能超过 125")
            if policy.max_leverage is not None and lev_val > policy.max_leverage:
                raise ValueError(f"目标杠杆 {lev_val}x 超过风控上限 {policy.max_leverage}x")
            client = self.client_for(env)
            if not client.configured:
                raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")
            inst = instrument_id(inst_id)
            mode = "isolated" if margin_mode == "isolated" else "cross"
            acct_cfg = await client.get_account_config()
            if acct_cfg.get("posMode") == "long_short_mode":
                res_long = await client.set_leverage(inst, str(lev_val), mode, pos_side="long")
                res_short = await client.set_leverage(inst, str(lev_val), mode, pos_side="short")
                result: dict[str, object] = {"long": res_long, "short": res_short}
            else:
                result = await client.set_leverage(inst, str(lev_val), mode)
            await self._audit(
                env,
                "leverage_updated",
                f"调整杠杆：{inst}",
                f"来源={source} · {mode} {lev_val}x",
                data={"source": source, "instrument": inst, "margin_mode": mode, "leverage": str(lev_val)},
            )
            return {"status": "updated", "instrument": inst, "margin_mode": mode, "leverage": str(lev_val), "result": result}

    async def place_algo_order(
        self,
        env: Environment,
        payload: Mapping[str, object],
        *,
        source: ExecutionSource = "manual",
    ) -> dict[str, object]:
        async with self._locks[env]:
            policy = self.get_risk_policy(env)
            if policy.kill_switch and source != "emergency":
                raise ValueError("全局一键急停已激活，拒绝提交止盈止损单")
            client = self.client_for(env)
            if not client.configured:
                raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")
            inst = instrument_id(str(payload.get("instId") or ""))
            body = dict(payload)
            body["instId"] = inst
            resp = await client.place_algo_order(body)
            algo_id = str(resp.get("algoId") or "")
            await self._audit(
                env,
                "algo_order_placed",
                f"挂设止盈止损：{inst}",
                f"来源={source} · algoId={algo_id}",
                data={"source": source, "instrument": inst, "algo_id": algo_id},
            )
            return {"status": "submitted", "instrument": inst, "algo_id": algo_id, "result": resp}

    async def cancel_algo_orders(
        self,
        env: Environment,
        items: Sequence[Mapping[str, object]],
        *,
        source: ExecutionSource = "manual",
    ) -> dict[str, object]:
        async with self._locks[env]:
            policy = self.get_risk_policy(env)
            if policy.kill_switch and source != "emergency":
                raise ValueError("全局一键急停已激活，拒绝撤销止盈止损单")
            client = self.client_for(env)
            if not client.configured:
                raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")
            clean_items = [dict(item) for item in items]
            resp = await client.cancel_algo_orders(clean_items)
            await self._audit(
                env,
                "algo_orders_canceled",
                f"撤销止盈止损（{len(clean_items)} 笔）",
                f"来源={source}",
                data={"source": source, "count": len(clean_items)},
            )
            return {"status": "canceled", "count": len(clean_items), "result": resp}

    async def history_snapshot(
        self,
        env: Environment,
        begin_ms: int,
        end_ms: int,
        inst_id: str | None = None,
    ) -> dict[str, object]:
        client = self.client_for(env)
        if not client.configured:
            raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")
        inst = instrument_id(inst_id) if inst_id else None
        fills = await client.get_fills_history(begin_ms, end_ms, inst_id=inst)
        orders = await client.get_orders_history(begin_ms, end_ms, inst_id=inst)
        bills = await client.get_bills_history(begin_ms, end_ms)
        return {
            "env": env,
            "begin_ms": int(begin_ms),
            "end_ms": int(end_ms),
            "fills": fills,
            "orders": orders,
            "bills": bills,
        }

    async def review_snapshot(
        self,
        env: Environment,
        begin_ms: int,
        end_ms: int,
        *,
        inst_id: str | None = None,
        sync_exchange: bool = False,
    ) -> dict[str, object]:
        review_scope = f"review:{env}"
        clean_inst = instrument_id(inst_id) if inst_id else None
        synced_fills = 0
        if sync_exchange:
            raw = await self.history_snapshot(env, begin_ms, end_ms, inst_id=clean_inst)
            fills_in = raw.get("fills")
            orders_in = raw.get("orders")
            bills_in = raw.get("bills")

            def _persist() -> int:
                count = 0
                if isinstance(fills_in, list):
                    for row in fills_in:
                        if isinstance(row, Mapping):
                            key = str(row.get("billId") or row.get("tradeId") or row.get("ordId") or "")
                            if key:
                                self.store.put_record("fills", key, dict(row), review_scope)
                                count += 1
                if isinstance(orders_in, list):
                    for row in orders_in:
                        if isinstance(row, Mapping) and row.get("ordId"):
                            self.store.put_record("orders", str(row["ordId"]), dict(row), review_scope)
                if isinstance(bills_in, list):
                    for row in bills_in:
                        if isinstance(row, Mapping) and row.get("billId"):
                            self.store.put_record("bills", str(row["billId"]), dict(row), review_scope)
                return count

            synced_fills = await asyncio.to_thread(_persist)

        def _build() -> dict[str, object]:
            stored_fills = [row for _, row in self.store.list_records("fills", review_scope, limit=5000)]
            stored_orders = [row for _, row in self.store.list_records("orders", review_scope, limit=5000)]
            stored_bills = [row for _, row in self.store.list_records("bills", review_scope, limit=5000)]
            notes_map = {key: row for key, row in self.store.list_records("journal_note", review_scope, limit=5000)}
            all_trades, unassigned = aggregate(stored_fills, stored_bills, stored_orders)
            now_ms = int(time.time() * 1000)
            filtered: list[dict[str, object]] = []
            for trade in all_trades:
                trade_id = str(trade["id"])
                trade["note"] = dict(notes_map.get(trade_id, {}))
                start_ms = int(str(trade.get("start") or 0))
                finish_ms = int(str(trade.get("end") or now_ms))
                if finish_ms < begin_ms or start_ms > end_ms:
                    continue
                if clean_inst and str(trade.get("instrument") or "") != clean_inst:
                    continue
                filtered.append(trade)
            filtered.sort(key=lambda row: int(str(row.get("start") or 0)), reverse=True)
            stats = compute_review_statistics(filtered)
            closed_sorted = sorted(
                (row for row in filtered if row.get("status") == "closed"),
                key=lambda row: (int(str(row.get("end") or 0)), str(row["id"])),
            )
            equity_curve: list[dict[str, object]] = []
            cum = Decimal(0)
            for row in closed_sorted:
                cum += number(row.get("net") or "0")
                equity_curve.append({"time": int(str(row.get("end") or row.get("start") or 0)), "equity": cum})
            trade_ids = {str(row["id"]) for row in filtered}
            insts = {str(row.get("instrument") or "") for row in filtered}
            scoped_unassigned = [
                item
                for item in unassigned
                if str(item.get("trade") or "") in trade_ids
                or (item.get("trade") is None and str(item.get("instrument") or "") in insts)
            ]
            encoded = json_safe({
                "env": env,
                "begin_ms": int(begin_ms),
                "end_ms": int(end_ms),
                "synced_fills": synced_fills,
                "trades": filtered,
                "statistics": stats,
                "equity_curve": equity_curve,
                "unassigned_costs": scoped_unassigned,
            })
            assert isinstance(encoded, dict)
            return encoded

        return await asyncio.to_thread(_build)

    def save_review_note(
        self,
        env: Environment,
        trade_id: str,
        note: Mapping[str, object],
    ) -> dict[str, object]:
        clean_id = trade_id.strip()
        if not clean_id or len(clean_id) > 200:
            raise ValueError("交易标识无效")
        risk_text = str(note.get("risk_budget") or "").strip()
        if risk_text:
            number(risk_text, "初始风险", positive=True)
        raw_tags = note.get("tags")
        tags = [str(item).strip() for item in raw_tags if str(item).strip()] if isinstance(raw_tags, list) else []
        cleaned: dict[str, object] = {
            "version": 1,
            "reason": str(note.get("reason") or "").strip(),
            "mistake": str(note.get("mistake") or "").strip(),
            "tags": tags[:32],
            "risk_budget": risk_text,
            "updated_at": time.time(),
        }
        self.store.put_record("journal_note", clean_id, cleaned, f"review:{env}")
        return {"env": env, "trade_id": clean_id, "note": cleaned}

    async def equity_history(
        self,
        env: Environment,
        *,
        days: int = 30,
    ) -> dict[str, object]:
        """聚合 OKX 账户账单历史 + 服务端权益快照 + 实时余额，返回资金历史曲线与变动明细。"""
        safe_days = max(1, min(int(days), 90))
        now_s = time.time()
        now_ms = int(now_s * 1000)
        begin_ms = now_ms - safe_days * 86_400_000
        client = self.client_for(env)

        bill_type_labels: dict[str, str] = {
            "1": "划转",
            "2": "交易",
            "3": "交割",
            "4": "强减",
            "5": "强平",
            "6": "强制换币",
            "7": "扣息",
            "8": "资金费",
            "9": "自动减仓",
            "10": "穿仓补偿",
            "11": "系统换币",
            "12": "策略划转",
            "13": "抵扣",
            "14": "跟单分润",
            "22": "赔付",
        }

        warnings: list[str] = []
        live_balance: dict[str, object] = {}
        raw_bills: list[dict[str, object]] = []

        if client.configured:
            try:
                live_balance = await client.get_balance()
                await asyncio.to_thread(self._record_equity_snapshot, env, live_balance, now=now_s)
            except Exception as exc:
                warnings.append(f"拉取实时余额失败：{exc}")

            async def _fetch_pages(archive: bool, max_pages: int) -> list[dict[str, object]]:
                collected: list[dict[str, object]] = []
                after: str | None = None
                for _ in range(max_pages):
                    batch = await client.get_account_bills(
                        begin_ms,
                        now_ms,
                        ccy="USDT",
                        archive=archive,
                        limit=100,
                        after=after,
                    )
                    if not batch:
                        break
                    collected.extend(batch)
                    if len(batch) < 100:
                        break
                    last_id = str(batch[-1].get("billId") or "").strip()
                    if not last_id or last_id == after:
                        break
                    after = last_id
                return collected

            seen_bill_ids: set[str] = set()
            for use_archive, pages in ((False, 3), (True, 5)) if safe_days > 7 else ((False, 4),):
                try:
                    fetched = await _fetch_pages(use_archive, pages)
                except Exception as exc:
                    if not use_archive:
                        warnings.append(f"拉取近期账单失败：{exc}")
                    else:
                        warnings.append(f"拉取归档账单失败：{exc}")
                    continue
                for row in fetched:
                    bid = str(row.get("billId") or "").strip()
                    if bid and bid in seen_bill_ids:
                        continue
                    if bid:
                        seen_bill_ids.add(bid)
                    raw_bills.append(row)

        def _assemble() -> dict[str, object]:
            stored = self.store.list_records("equity_snapshot", _scope(env), limit=4000)
            snapshots: list[dict[str, object]] = []
            for _, row in stored:
                try:
                    ts_ms = int(str(row.get("time") or 0))
                    eq_val = number(row.get("total_eq") or "0")
                except (ValueError, TypeError):
                    continue
                if begin_ms <= ts_ms <= now_ms:
                    snapshots.append({
                        "time": ts_ms,
                        "equity": eq_val,
                        "avail_eq": str(row.get("avail_eq") or ""),
                        "upl": str(row.get("upl") or ""),
                        "source": "snapshot",
                    })

            parsed_bills: list[dict[str, object]] = []
            total_pnl = Decimal(0)
            total_fee = Decimal(0)
            total_funding = Decimal(0)
            net_transfer = Decimal(0)

            for row in raw_bills:
                try:
                    ts_ms = int(str(row.get("ts") or 0))
                except (ValueError, TypeError):
                    continue
                if ts_ms < begin_ms or ts_ms > now_ms:
                    continue
                b_type = str(row.get("type") or "").strip()
                bal_chg = _decimal_or_zero(row.get("balChg"))
                pnl = _decimal_or_zero(row.get("pnl"))
                fee = _decimal_or_zero(row.get("fee"))
                bal_raw = row.get("bal")
                bal_val: Decimal | None = None
                if bal_raw not in (None, ""):
                    try:
                        bal_val = number(bal_raw)
                    except ValueError:
                        bal_val = None
                if b_type in ("1", "12"):
                    net_transfer += bal_chg
                elif b_type == "8":
                    total_funding += bal_chg
                total_pnl += pnl
                total_fee += fee
                parsed_bills.append({
                    "bill_id": str(row.get("billId") or ""),
                    "ts": ts_ms,
                    "type": b_type,
                    "type_label": bill_type_labels.get(b_type, f"类型 {b_type}" if b_type else "其他"),
                    "inst_id": str(row.get("instId") or ""),
                    "bal_chg": bal_chg,
                    "pnl": pnl,
                    "fee": fee,
                    "bal": bal_val,
                    "notes": str(row.get("notes") or ""),
                })

            parsed_bills.sort(key=lambda item: (int(str(item["ts"])), str(item["bill_id"])), reverse=True)

            # 合并账单余额轨迹 + 权益快照 + 当前实时权益（按秒去重，优先保留实时/快照）
            by_sec: dict[int, dict[str, object]] = {}
            for item in reversed(parsed_bills):
                bill_bal = item.get("bal")
                if not isinstance(bill_bal, Decimal):
                    continue
                ts_ms = int(str(item["ts"]))
                by_sec[ts_ms // 1000] = {"time": ts_ms, "equity": bill_bal, "source": "bill"}
            for snap in snapshots:
                ts_ms = int(str(snap["time"]))
                by_sec[ts_ms // 1000] = {"time": ts_ms, "equity": snap["equity"], "source": "snapshot"}

            live_total, live_avail, live_upl = account_balance_metrics(live_balance)
            if live_total is not None:
                by_sec[now_ms // 1000] = {"time": now_ms, "equity": live_total, "source": "live"}

            curve = [by_sec[sec] for sec in sorted(by_sec)]
            values: list[Decimal] = []
            for item in curve:
                eq_obj = item.get("equity")
                if isinstance(eq_obj, Decimal):
                    values.append(eq_obj)
            start_eq = values[0] if values else live_total
            current_eq = live_total if live_total is not None else (values[-1] if values else None)
            high_eq = max(values) if values else current_eq
            low_eq = min(values) if values else current_eq
            change_usdt = (current_eq - start_eq) if (current_eq is not None and start_eq is not None) else None
            change_pct = (
                (change_usdt / start_eq) * Decimal("100")
                if (change_usdt is not None and start_eq is not None and start_eq > 0)
                else None
            )
            max_dd_pct = Decimal(0)
            peak: Decimal | None = None
            for val in values:
                if peak is None or val > peak:
                    peak = val
                elif peak > 0:
                    dd = ((peak - val) / peak) * Decimal("100")
                    if dd > max_dd_pct:
                        max_dd_pct = dd

            encoded = json_safe({
                "env": env,
                "configured": client.configured,
                "days": safe_days,
                "begin_ms": begin_ms,
                "end_ms": now_ms,
                "curve": curve,
                "bills": parsed_bills[:300],
                "summary": {
                    "current_equity": current_eq,
                    "avail_equity": live_avail,
                    "upl": live_upl,
                    "start_equity": start_eq,
                    "change_usdt": change_usdt,
                    "change_pct": change_pct,
                    "high_equity": high_eq,
                    "low_equity": low_eq,
                    "max_drawdown_pct": max_dd_pct if values else None,
                    "total_pnl": total_pnl,
                    "total_fee": total_fee,
                    "total_funding": total_funding,
                    "net_transfer": net_transfer,
                    "bill_count": len(parsed_bills),
                    "snapshot_count": len(snapshots),
                },
                "warnings": warnings,
            })
            assert isinstance(encoded, dict)
            return encoded

        return await asyncio.to_thread(_assemble)
