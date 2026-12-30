"""统一可配置风控策略、AI 分级预算校验与全局一键急停（Kill Switch）模型。

零 Qt、零网络 I/O 依赖，供云端自动执行引擎、AI 执行工具与桌面总控台共同使用。
原则：
- 全局 Kill Switch 具有最高优先级，仅允许显式紧急平仓（source="emergency"）穿透；
- 普通平仓减仓动作（is_reduce_only=True）不被日亏熔断、敞口上限或 reduce_only 降级阻断；
- 日亏、连亏、总敞口、单笔金额、最大杠杆与 AI 自主单笔预算均由用户自定义开关与阈值。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from .models import instrument_id, number

ExecutionSource = Literal["manual", "strategy", "signal_follow", "ai_copilot", "ai_autonomous", "emergency"]


def _optional_positive_decimal(raw: object, label: str) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    return number(raw, label, positive=True)


def _positive_int(raw: object, label: str, *, minimum: int = 1, maximum: int = 1000) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数")
    return value


def _parse_bool(raw: object, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError("布尔风控配置无效")


@dataclass(frozen=True)
class RiskPolicy:
    """按账户/环境独立配置的风控与熔断策略。"""

    kill_switch: bool = False
    kill_switch_reason: str = ""
    reduce_only: bool = False
    require_stop_loss: bool = True

    daily_loss_limit_enabled: bool = False
    daily_loss_limit_usdt: Decimal | None = None
    daily_loss_limit_pct: Decimal | None = None

    max_exposure_enabled: bool = False
    max_total_notional_usdt: Decimal | None = None
    max_single_order_notional_usdt: Decimal | None = None

    max_consecutive_losses_enabled: bool = False
    max_consecutive_losses: int = 5

    max_leverage: Decimal | None = None
    ai_autonomous_max_order_usdt: Decimal | None = None
    max_quote_age_seconds: int = 15
    max_account_age_seconds: int = 20
    allowed_instruments: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.daily_loss_limit_pct is not None and not Decimal(0) < self.daily_loss_limit_pct <= Decimal(100):
            raise ValueError("单日亏损比例上限须在 0—100% 之间")
        if self.max_leverage is not None and not Decimal(0) < self.max_leverage <= Decimal(125):
            raise ValueError("最大杠杆上限须在 0—125 之间")
        if self.max_consecutive_losses < 1:
            raise ValueError("连续亏损熔断阈值须至少为 1")
        if self.max_quote_age_seconds < 1 or self.max_account_age_seconds < 1:
            raise ValueError("行情与账户新鲜度阈值须至少为 1 秒")

    def to_dict(self) -> dict[str, object]:
        return {
            "kill_switch": self.kill_switch,
            "kill_switch_reason": self.kill_switch_reason,
            "reduce_only": self.reduce_only,
            "require_stop_loss": self.require_stop_loss,
            "daily_loss_limit_enabled": self.daily_loss_limit_enabled,
            "daily_loss_limit_usdt": str(self.daily_loss_limit_usdt) if self.daily_loss_limit_usdt is not None else None,
            "daily_loss_limit_pct": str(self.daily_loss_limit_pct) if self.daily_loss_limit_pct is not None else None,
            "max_exposure_enabled": self.max_exposure_enabled,
            "max_total_notional_usdt": str(self.max_total_notional_usdt) if self.max_total_notional_usdt is not None else None,
            "max_single_order_notional_usdt": (
                str(self.max_single_order_notional_usdt) if self.max_single_order_notional_usdt is not None else None
            ),
            "max_consecutive_losses_enabled": self.max_consecutive_losses_enabled,
            "max_consecutive_losses": self.max_consecutive_losses,
            "max_leverage": str(self.max_leverage) if self.max_leverage is not None else None,
            "ai_autonomous_max_order_usdt": (
                str(self.ai_autonomous_max_order_usdt) if self.ai_autonomous_max_order_usdt is not None else None
            ),
            "max_quote_age_seconds": self.max_quote_age_seconds,
            "max_account_age_seconds": self.max_account_age_seconds,
            "allowed_instruments": list(self.allowed_instruments),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object] | None) -> RiskPolicy:
        if not raw:
            return cls()
        raw_allowed = raw.get("allowed_instruments")
        allowed: list[str] = []
        if isinstance(raw_allowed, (list, tuple)):
            for item in raw_allowed:
                text = str(item).strip()
                if text:
                    sym = instrument_id(text)
                    if sym not in allowed:
                        allowed.append(sym)
        elif raw_allowed not in (None, ""):
            raise ValueError("合约白名单格式无效")
        return cls(
            kill_switch=_parse_bool(raw.get("kill_switch"), False),
            kill_switch_reason=str(raw.get("kill_switch_reason") or "").strip(),
            reduce_only=_parse_bool(raw.get("reduce_only"), False),
            require_stop_loss=_parse_bool(raw.get("require_stop_loss"), True),
            daily_loss_limit_enabled=_parse_bool(raw.get("daily_loss_limit_enabled"), False),
            daily_loss_limit_usdt=_optional_positive_decimal(raw.get("daily_loss_limit_usdt"), "日亏 USDT 上限"),
            daily_loss_limit_pct=_optional_positive_decimal(raw.get("daily_loss_limit_pct"), "日亏比例上限"),
            max_exposure_enabled=_parse_bool(raw.get("max_exposure_enabled"), False),
            max_total_notional_usdt=_optional_positive_decimal(raw.get("max_total_notional_usdt"), "总敞口上限"),
            max_single_order_notional_usdt=_optional_positive_decimal(
                raw.get("max_single_order_notional_usdt"), "单笔名义金额上限"
            ),
            max_consecutive_losses_enabled=_parse_bool(raw.get("max_consecutive_losses_enabled"), False),
            max_consecutive_losses=_positive_int(raw.get("max_consecutive_losses", 5), "连续亏损熔断次数"),
            max_leverage=_optional_positive_decimal(raw.get("max_leverage"), "最大杠杆"),
            ai_autonomous_max_order_usdt=_optional_positive_decimal(
                raw.get("ai_autonomous_max_order_usdt"), "AI 自主单笔上限"
            ),
            max_quote_age_seconds=_positive_int(raw.get("max_quote_age_seconds", 15), "行情新鲜度上限", maximum=3600),
            max_account_age_seconds=_positive_int(raw.get("max_account_age_seconds", 20), "账户新鲜度上限", maximum=3600),
            allowed_instruments=tuple(allowed),
        )


@dataclass(frozen=True)
class RiskOrderContext:
    """待校验的开平仓或调仓请求摘要。"""

    instrument: str
    is_reduce_only: bool
    notional_usdt: Decimal
    has_stop_loss: bool = False
    leverage: Decimal | None = None

    def __post_init__(self) -> None:
        instrument_id(self.instrument)
        number(self.notional_usdt, "名义金额", positive=not self.is_reduce_only)
        if self.leverage is not None:
            number(self.leverage, "杠杆倍数", positive=True)


@dataclass(frozen=True)
class RiskAccountSnapshot:
    """用于风控评估的实时账户与行情健康快照。"""

    equity_usdt: Decimal
    daily_pnl_usdt: Decimal = Decimal(0)
    total_notional_usdt: Decimal = Decimal(0)
    consecutive_losses: int = 0
    quote_age_seconds: float = 0.0
    account_age_seconds: float = 0.0


@dataclass(frozen=True)
class RiskDecision:
    """风控闸门裁决结果。"""

    allowed: bool
    code: str
    reason: str
    trigger_reduce_only: bool = False


def evaluate_risk(
    policy: RiskPolicy,
    order: RiskOrderContext,
    snapshot: RiskAccountSnapshot,
    *,
    source: ExecutionSource = "strategy",
) -> RiskDecision:
    """按固定优先级校验订单请求，返回确定性风控裁决。"""
    # 1. 全局急停具有最高优先权：仅允许显式紧急清仓通道穿透。
    if policy.kill_switch:
        if source == "emergency" and order.is_reduce_only:
            return RiskDecision(True, "EMERGENCY_CLOSE", "急停紧急平仓放行")
        detail = f"（{policy.kill_switch_reason}）" if policy.kill_switch_reason else ""
        return RiskDecision(False, "KILL_SWITCH", f"全局急停已激活{detail}，拒绝执行订单")

    # 2. 减仓/平仓动作始终优先放行，不被熔断或仅平仓降级阻断。
    if order.is_reduce_only:
        return RiskDecision(True, "REDUCE_ONLY_ALLOW", "平仓减风险请求放行")

    # 3. 仅平仓模式阻断所有新开仓与反手加仓。
    if policy.reduce_only:
        return RiskDecision(False, "REDUCE_ONLY_MODE", "当前处于仅平仓模式，禁止新开仓")

    # 4. 基础新鲜度与合约白名单底线。
    inst = instrument_id(order.instrument)
    if policy.allowed_instruments and inst not in policy.allowed_instruments:
        return RiskDecision(False, "INSTRUMENT_NOT_ALLOWED", f"合约 {inst} 不在允许交易白名单内")
    if snapshot.quote_age_seconds < -5 or snapshot.quote_age_seconds > policy.max_quote_age_seconds:
        return RiskDecision(False, "STALE_QUOTE", "行情数据已过期，拒绝新开仓")
    if snapshot.account_age_seconds < 0 or snapshot.account_age_seconds > policy.max_account_age_seconds:
        return RiskDecision(False, "STALE_ACCOUNT", "账户数据已过期，拒绝新开仓")
    if snapshot.equity_usdt <= 0:
        return RiskDecision(False, "INVALID_EQUITY", "账户权益不足，无法开仓")

    # 5. 默认止损保护（用户可在策略层按需关闭）。
    if policy.require_stop_loss and not order.has_stop_loss:
        return RiskDecision(False, "STOP_LOSS_REQUIRED", "当前风控要求新开仓必须设置止损保护")

    # 6. 可选日亏熔断。
    if policy.daily_loss_limit_enabled:
        daily_loss = -snapshot.daily_pnl_usdt if snapshot.daily_pnl_usdt < 0 else Decimal(0)
        if policy.daily_loss_limit_usdt is not None and daily_loss >= policy.daily_loss_limit_usdt:
            return RiskDecision(
                False,
                "DAILY_LOSS_USDT_LIMIT",
                f"当日亏损 {daily_loss:.2f} USDT 已达上限 {policy.daily_loss_limit_usdt:.2f} USDT",
                trigger_reduce_only=True,
            )
        if policy.daily_loss_limit_pct is not None:
            loss_pct = daily_loss / snapshot.equity_usdt * Decimal(100)
            if loss_pct >= policy.daily_loss_limit_pct:
                return RiskDecision(
                    False,
                    "DAILY_LOSS_PCT_LIMIT",
                    f"当日亏损比例 {loss_pct:.2f}% 已达上限 {policy.daily_loss_limit_pct:.2f}%",
                    trigger_reduce_only=True,
                )

    # 7. 可选连续亏损熔断。
    if policy.max_consecutive_losses_enabled and snapshot.consecutive_losses >= policy.max_consecutive_losses:
        return RiskDecision(
            False,
            "CONSECUTIVE_LOSS_LIMIT",
            f"连续亏损已达 {snapshot.consecutive_losses} 笔，触发熔断暂停新开仓",
            trigger_reduce_only=True,
        )

    # 8. 可选敞口与单笔名义上限。
    if policy.max_exposure_enabled:
        if (
            policy.max_single_order_notional_usdt is not None
            and order.notional_usdt > policy.max_single_order_notional_usdt
        ):
            return RiskDecision(
                False,
                "SINGLE_ORDER_LIMIT",
                f"单笔名义金额 {order.notional_usdt:.2f} USDT 超过上限 {policy.max_single_order_notional_usdt:.2f} USDT",
            )
        projected = snapshot.total_notional_usdt + order.notional_usdt
        if policy.max_total_notional_usdt is not None and projected > policy.max_total_notional_usdt:
            return RiskDecision(
                False,
                "MAX_EXPOSURE_LIMIT",
                f"开仓后总敞口 {projected:.2f} USDT 超过上限 {policy.max_total_notional_usdt:.2f} USDT",
            )

    # 9. 可选最大杠杆与 AI Autonomous 专属预算上限。
    if policy.max_leverage is not None and order.leverage is not None and order.leverage > policy.max_leverage:
        return RiskDecision(
            False,
            "MAX_LEVERAGE_LIMIT",
            f"委托杠杆 {order.leverage}x 超过上限 {policy.max_leverage}x",
        )
    if (
        source == "ai_autonomous"
        and policy.ai_autonomous_max_order_usdt is not None
        and order.notional_usdt > policy.ai_autonomous_max_order_usdt
    ):
        return RiskDecision(
            False,
            "AI_AUTONOMOUS_BUDGET_LIMIT",
            f"AI 自主下单名义金额 {order.notional_usdt:.2f} USDT 超过专属上限 {policy.ai_autonomous_max_order_usdt:.2f} USDT",
        )

    return RiskDecision(True, "OK", "风控校验通过")
