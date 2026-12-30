"""AI Co-pilot 确认执行提案工具与 Autonomous 全自主云端执行工具。

所有实际交易工具均异步路由至云端服务器（免代理），并受三档权限模式（plan / copilot / autonomous）、
本地 + 云端双重风控策略（RiskPolicy）与全局一键急停（Kill Switch）保护。
"""
from __future__ import annotations

from decimal import Decimal
import time
from typing import TYPE_CHECKING, Literal
import uuid

from coinpilot_ai.integrations.transport import ApiError
from coinpilot_ai.trading.models import OrderDraft, instrument_id, number

from ..models import JsonValue
from ..transport import RequestHandle
from .base import ToolCallback, ToolContext, ToolDefinition, ToolResult
from .market import INSTRUMENT, immediate, payload, schema

if TYPE_CHECKING:
    from coinpilot_ai.application.service import CockpitService


def _validate_order_fields(arguments: dict[str, JsonValue]) -> OrderDraft:
    draft = OrderDraft.from_ai(arguments)
    instrument_id(draft.instrument)
    if not draft.size:
        raise ValueError("缺少下单张数 size")
    number(draft.size, "size", positive=True)
    if draft.order_type == "limit" and not draft.price:
        raise ValueError("限价单必须填写价格 price")
    for field in ("price", "stop_loss", "take_profit"):
        value = getattr(draft, field)
        if value:
            number(value, field, positive=True)
    if draft.price and draft.stop_loss and draft.action == "open":
        entry, stop = number(draft.price), number(draft.stop_loss)
        if (draft.direction == "long" and stop >= entry) or (draft.direction == "short" and stop <= entry):
            raise ValueError("止损方向无效")
    if draft.price and draft.take_profit and draft.action == "open":
        entry, target = number(draft.price), number(draft.take_profit)
        if (draft.direction == "long" and target <= entry) or (draft.direction == "short" and target >= entry):
            raise ValueError("止盈方向无效")
    return draft


def _order_properties() -> dict[str, JsonValue]:
    props: dict[str, JsonValue] = {
        key: {"type": "string", "maxLength": 4000 if key == "reason" else 80}
        for key in ("size", "price", "stop_loss", "take_profit", "reason", "leverage")
    }
    props.update(
        instrument=INSTRUMENT,
        action={"type": "string", "enum": ["open", "close"]},
        direction={"type": "string", "enum": ["long", "short"]},
        order_type={"type": "string", "enum": ["market", "limit"]},
        margin={"type": "string", "enum": ["cross", "isolated"]},
    )
    return props


def _wrap_async(
    start_fn: object,
    callback: ToolCallback,
    source_label: str,
    note: str,
) -> RequestHandle:
    active = [True]

    def done(result: dict[str, object] | None, error: ApiError | None) -> None:
        if not active[0]:
            return
        active[0] = False
        if error or result is None:
            callback(ToolResult.failure(f"云端执行失败：{error}" if error else "云端返回空响应"))
            return
        order_obj = result.get("order")
        if isinstance(order_obj, dict) and order_obj.get("status") == "rejected_by_risk":
            code = str(order_obj.get("code") or "RISK")
            reason = str(order_obj.get("reason") or "风控拦截")
            callback(ToolResult(False, time.time(), source_label, "live", (f"云端风控拦截（{code}）：{reason}",), payload(result)))
            return
        callback(ToolResult(True, time.time(), source_label, "live", (note,), payload(result)))

    assert callable(start_fn)
    start_fn(done)
    return RequestHandle(uuid.uuid4().hex, lambda: active.__setitem__(0, False))


class ExecutionTools:
    """为 Co-pilot（一键审批执行）与 Autonomous（全自主云端执行）模式提供受控交易工具。"""

    def __init__(self, service: "CockpitService") -> None:
        self.service = service

    def definitions(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                "propose_order",
                "Co-pilot 模式：准备结构化开平仓提案卡片，经用户一键批准后发送至云端执行",
                schema(_order_properties(), ("instrument", "action", "direction", "order_type", "margin", "size")),
                "copilot_action",
                self.propose_order,
            ),
            ToolDefinition(
                "propose_trade_action",
                "Co-pilot 模式：准备撤单或调整杠杆提案卡片，经用户一键批准后发送至云端执行",
                schema(
                    {
                        "action_kind": {"type": "string", "enum": ["cancel_order", "set_leverage"]},
                        "instrument": INSTRUMENT,
                        "order_id": {"type": "string", "maxLength": 80},
                        "leverage": {"type": "string", "maxLength": 20},
                        "margin": {"type": "string", "enum": ["cross", "isolated"]},
                        "reason": {"type": "string", "maxLength": 1000},
                    },
                    ("action_kind", "instrument"),
                ),
                "copilot_action",
                self.propose_trade_action,
            ),
            ToolDefinition(
                "execute_order",
                "Autonomous 模式：经风控与精度校验后直接路由至云端开仓或平仓（写入幂等订单与审计日志）",
                schema(_order_properties(), ("instrument", "action", "direction", "order_type", "margin", "size")),
                "autonomous_exec",
                self.execute_order,
            ),
            ToolDefinition(
                "close_position",
                "Autonomous 模式：通过云端市价平掉指定合约持仓（支持指定张数或全平）",
                schema(
                    {
                        "instrument": INSTRUMENT,
                        "direction": {"type": "string", "enum": ["long", "short"]},
                        "size": {"type": "string", "maxLength": 80},
                        "margin": {"type": "string", "enum": ["cross", "isolated"]},
                        "reason": {"type": "string", "maxLength": 1000},
                    },
                    ("instrument", "direction"),
                ),
                "autonomous_exec",
                self.close_position,
            ),
            ToolDefinition(
                "cancel_order",
                "Autonomous 模式：通过云端撤销指定合约的活动挂单",
                schema(
                    {
                        "instrument": INSTRUMENT,
                        "order_id": {"type": "string", "minLength": 1, "maxLength": 80},
                        "reason": {"type": "string", "maxLength": 1000},
                    },
                    ("instrument", "order_id"),
                ),
                "autonomous_exec",
                self.cancel_order,
            ),
            ToolDefinition(
                "set_leverage",
                "Autonomous 模式：通过云端调整指定合约的杠杆倍数（受风控最大杠杆限制）",
                schema(
                    {
                        "instrument": INSTRUMENT,
                        "leverage": {"type": "string", "minLength": 1, "maxLength": 20},
                        "margin": {"type": "string", "enum": ["cross", "isolated"]},
                        "reason": {"type": "string", "maxLength": 1000},
                    },
                    ("instrument", "leverage", "margin"),
                ),
                "autonomous_exec",
                self.set_leverage,
            ),
        ]

    def propose_order(self, context: ToolContext, arguments: dict[str, JsonValue], callback: ToolCallback) -> RequestHandle:
        def operation() -> ToolResult:
            draft = _validate_order_fields(arguments)
            proposal_id = "prop_" + uuid.uuid4().hex[:12]
            raw_lev = arguments.get("leverage")
            lev_str = str(raw_lev).strip() if isinstance(raw_lev, str) and raw_lev.strip() else ""
            return ToolResult(
                True,
                time.time(),
                "coinpilot_copilot",
                "live",
                ("Co-pilot 提案已就绪，点击「批准执行」后将发送至云端服务器执行",),
                payload({
                    "proposal": True,
                    "proposal_id": proposal_id,
                    "proposal_kind": "order",
                    "draft": draft.to_dict(),
                    "leverage": lev_str,
                }),
            )

        return immediate(operation, callback)

    def propose_trade_action(self, context: ToolContext, arguments: dict[str, JsonValue], callback: ToolCallback) -> RequestHandle:
        def operation() -> ToolResult:
            inst = instrument_id(str(arguments["instrument"]))
            kind = str(arguments["action_kind"])
            reason = str(arguments.get("reason") or "")
            proposal_id = "prop_" + uuid.uuid4().hex[:12]
            if kind == "cancel_order":
                ord_id = str(arguments.get("order_id") or "").strip()
                if not ord_id:
                    raise ValueError("撤单提案缺少 order_id")
                data_obj: dict[str, object] = {
                    "proposal": True,
                    "proposal_id": proposal_id,
                    "proposal_kind": "cancel_order",
                    "instrument": inst,
                    "order_id": ord_id,
                    "reason": reason,
                }
            else:
                lev = str(arguments.get("leverage") or "").strip()
                margin = str(arguments.get("margin") or "cross")
                if not lev:
                    raise ValueError("调杠杆提案缺少 leverage")
                number(lev, "杠杆倍数", positive=True)
                data_obj = {
                    "proposal": True,
                    "proposal_id": proposal_id,
                    "proposal_kind": "set_leverage",
                    "instrument": inst,
                    "leverage": lev,
                    "margin": margin,
                    "reason": reason,
                }
            return ToolResult(
                True,
                time.time(),
                "coinpilot_copilot",
                "live",
                ("Co-pilot 操作提案已就绪，点击「批准执行」后将发送至云端执行",),
                payload(data_obj),
            )

        return immediate(operation, callback)

    def execute_order(self, context: ToolContext, arguments: dict[str, JsonValue], callback: ToolCallback) -> RequestHandle:
        try:
            draft = _validate_order_fields(arguments)
            raw_lev = arguments.get("leverage")
            lev_str = str(raw_lev).strip() if isinstance(raw_lev, str) and raw_lev.strip() else None
            if not self.service.backend.configured:
                return immediate(lambda: ToolResult.failure("请先在「设置 → 云端后端」配置服务地址与 Token"), callback)
            if self.service.kill_switch_active:
                return immediate(lambda: ToolResult.failure("全局一键急停已激活，拒绝 AI 自主下单"), callback)
            lev_val = number(lev_str, "杠杆倍数", positive=True) if lev_str else None
            self.service.check_local_risk(draft, source="ai_autonomous", leverage=lev_val)
        except ValueError as exc:
            msg = str(exc)
            return immediate(lambda: ToolResult.failure(msg), callback)

        self.service.record_audit(
            "ai_autonomous_order",
            f"AI 自主下单请求（云端）：{draft.instrument}",
            f"{draft.action} {draft.direction} {draft.size} 张 ({draft.order_type})",
            {"draft": draft.to_dict()},
        )
        return _wrap_async(
            lambda cb: self.service.submit_order(
                draft,
                source="ai_autonomous",
                reason=draft.reason,
                leverage=lev_str,
                callback=cb,
            ),
            callback,
            "coinpilot_cloud_autonomous",
            "订单已由云端执行并记录审计日志",
        )

    def close_position(self, context: ToolContext, arguments: dict[str, JsonValue], callback: ToolCallback) -> RequestHandle:
        try:
            if not self.service.backend.configured:
                return immediate(lambda: ToolResult.failure("请先在「设置 → 云端后端」配置服务地址与 Token"), callback)
            if self.service.kill_switch_active:
                return immediate(lambda: ToolResult.failure("全局一键急停已激活，拒绝 AI 自主平仓"), callback)
            inst = instrument_id(str(arguments["instrument"]))
            direction = "long" if arguments["direction"] == "long" else "short"
            margin: Literal["cross", "isolated"] = "isolated" if arguments.get("margin") == "isolated" else "cross"
            raw_size = str(arguments.get("size") or "").strip()
            if not raw_size:
                available = Decimal(0)
                for pos in self.service.positions:
                    if pos.get("instId") != inst:
                        continue
                    amt = number(pos.get("pos", "0"))
                    if amt == 0:
                        continue
                    pside = str(pos.get("posSide") or "net")
                    pos_dir = ("long" if amt > 0 else "short") if pside == "net" else pside
                    if pos_dir == direction:
                        available += abs(number(pos.get("availPos") or pos["pos"]))
                if available <= 0:
                    return immediate(lambda: ToolResult.failure(f"当前没有可平的 {inst} {direction} 持仓"), callback)
                raw_size = str(available)
            draft = OrderDraft(
                instrument=inst,
                action="close",
                direction=direction,
                order_type="market",
                size=raw_size,
                margin=margin,
                reason=str(arguments.get("reason") or "AI 自主平仓"),
                source="ai",
            )
            self.service.check_local_risk(draft, source="ai_autonomous")
        except ValueError as exc:
            msg = str(exc)
            return immediate(lambda: ToolResult.failure(msg), callback)

        self.service.record_audit(
            "ai_autonomous_close",
            f"AI 自主平仓请求（云端）：{inst}",
            f"方向={direction} · 张数={raw_size}",
            {"draft": draft.to_dict()},
        )
        return _wrap_async(
            lambda cb: self.service.submit_order(
                draft,
                source="ai_autonomous",
                reason=draft.reason,
                callback=cb,
            ),
            callback,
            "coinpilot_cloud_autonomous",
            "平仓指令已由云端执行并记录审计日志",
        )

    def cancel_order(self, context: ToolContext, arguments: dict[str, JsonValue], callback: ToolCallback) -> RequestHandle:
        if not self.service.backend.configured:
            return immediate(lambda: ToolResult.failure("请先在「设置 → 云端后端」配置服务地址与 Token"), callback)
        if self.service.kill_switch_active:
            return immediate(lambda: ToolResult.failure("全局急停已激活，拒绝 AI 撤单"), callback)
        inst = instrument_id(str(arguments["instrument"]))
        ord_id = str(arguments["order_id"]).strip()
        self.service.record_audit(
            "ai_autonomous_cancel",
            f"AI 自主撤单请求（云端）：{inst}",
            f"ordId={ord_id}",
            {"instrument": inst, "order_id": ord_id},
        )
        return _wrap_async(
            lambda cb: self.service.cancel_order(inst, ord_id, source="ai_autonomous", callback=cb),
            callback,
            "coinpilot_cloud_autonomous",
            "撤单指令已由云端执行",
        )

    def set_leverage(self, context: ToolContext, arguments: dict[str, JsonValue], callback: ToolCallback) -> RequestHandle:
        if not self.service.backend.configured:
            return immediate(lambda: ToolResult.failure("请先在「设置 → 云端后端」配置服务地址与 Token"), callback)
        if self.service.kill_switch_active:
            return immediate(lambda: ToolResult.failure("全局急停已激活，拒绝 AI 调整杠杆"), callback)
        inst = instrument_id(str(arguments["instrument"]))
        lev_val = number(arguments["leverage"], "杠杆倍数", positive=True)
        policy = self.service.risk_policy()
        if policy.max_leverage is not None and lev_val > policy.max_leverage:
            return immediate(lambda: ToolResult.failure(f"目标杠杆 {lev_val}x 超过风控上限 {policy.max_leverage}x"), callback)
        margin: Literal["cross", "isolated"] = "isolated" if arguments.get("margin") == "isolated" else "cross"
        self.service.record_audit(
            "ai_autonomous_leverage",
            f"AI 自主调杠杆请求（云端）：{inst}",
            f"{margin} {lev_val}x",
            {"instrument": inst, "leverage": str(lev_val), "margin": margin},
        )
        return _wrap_async(
            lambda cb: self.service.set_leverage(inst, str(lev_val), margin, source="ai_autonomous", callback=cb),
            callback,
            "coinpilot_cloud_autonomous",
            "杠杆调整已由云端执行",
        )
