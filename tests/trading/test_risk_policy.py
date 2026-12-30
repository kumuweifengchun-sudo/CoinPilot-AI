"""验证可配置风控模型与 Kill Switch 优先权。"""
from __future__ import annotations

from decimal import Decimal

from coinpilot_ai.trading.risk_policy import (
    RiskAccountSnapshot,
    RiskOrderContext,
    RiskPolicy,
    evaluate_risk,
)


def test_kill_switch_blocks_everything_except_emergency_close() -> None:
    policy = RiskPolicy(kill_switch=True, kill_switch_reason="人工一键急停")
    snap = RiskAccountSnapshot(equity_usdt=Decimal("10000"))
    open_order = RiskOrderContext("BTC-USDT-SWAP", is_reduce_only=False, notional_usdt=Decimal("500"), has_stop_loss=True)
    close_order = RiskOrderContext("BTC-USDT-SWAP", is_reduce_only=True, notional_usdt=Decimal("500"))

    assert not evaluate_risk(policy, open_order, snap, source="strategy").allowed
    assert evaluate_risk(policy, open_order, snap, source="ai_autonomous").code == "KILL_SWITCH"
    assert not evaluate_risk(policy, close_order, snap, source="strategy").allowed
    assert evaluate_risk(policy, close_order, snap, source="emergency").allowed


def test_optional_circuit_breakers_respect_user_toggles_and_allow_close() -> None:
    snap = RiskAccountSnapshot(
        equity_usdt=Decimal("10000"),
        daily_pnl_usdt=Decimal("-800"),
        total_notional_usdt=Decimal("25000"),
        consecutive_losses=6,
    )
    open_no_sl = RiskOrderContext("BTC-USDT-SWAP", is_reduce_only=False, notional_usdt=Decimal("5000"), has_stop_loss=False)
    close_order = RiskOrderContext("BTC-USDT-SWAP", is_reduce_only=True, notional_usdt=Decimal("5000"))

    # 用户关闭可选熔断与止损保护时应直接放行
    permissive = RiskPolicy(
        require_stop_loss=False,
        daily_loss_limit_enabled=False,
        max_exposure_enabled=False,
        max_consecutive_losses_enabled=False,
    )
    assert evaluate_risk(permissive, open_no_sl, snap, source="strategy").allowed

    # 开启止损保护后拦截无止损开仓
    with_sl = RiskPolicy(require_stop_loss=True)
    assert evaluate_risk(with_sl, open_no_sl, snap, source="strategy").code == "STOP_LOSS_REQUIRED"

    # 开启日亏熔断后拦截新开仓并标记 trigger_reduce_only，但不阻断平仓
    with_daily = RiskPolicy(daily_loss_limit_enabled=True, daily_loss_limit_usdt=Decimal("500"))
    open_with_sl = RiskOrderContext("BTC-USDT-SWAP", is_reduce_only=False, notional_usdt=Decimal("500"), has_stop_loss=True)
    decision = evaluate_risk(with_daily, open_with_sl, snap, source="strategy")
    assert not decision.allowed
    assert decision.code == "DAILY_LOSS_USDT_LIMIT"
    assert decision.trigger_reduce_only is True
    assert evaluate_risk(with_daily, close_order, snap, source="strategy").allowed

    # 开启连亏熔断
    with_streak = RiskPolicy(max_consecutive_losses_enabled=True, max_consecutive_losses=5)
    streak_dec = evaluate_risk(with_streak, open_with_sl, snap, source="strategy")
    assert not streak_dec.allowed and streak_dec.code == "CONSECUTIVE_LOSS_LIMIT"

    # 开启敞口限制
    with_exposure = RiskPolicy(
        max_exposure_enabled=True,
        max_total_notional_usdt=Decimal("25200"),
        max_single_order_notional_usdt=Decimal("1000"),
    )
    assert evaluate_risk(with_exposure, open_with_sl, snap, source="strategy").code == "MAX_EXPOSURE_LIMIT"


def test_ai_autonomous_budget_leverage_whitelist_and_serialization() -> None:
    raw: dict[str, object] = {
        "require_stop_loss": True,
        "max_leverage": "5",
        "ai_autonomous_max_order_usdt": "300",
        "allowed_instruments": ["BTCUSDT", "ETH-USDT-SWAP"],
        "daily_loss_limit_enabled": True,
        "daily_loss_limit_pct": "3.5",
    }
    policy = RiskPolicy.from_mapping(raw)
    roundtrip = RiskPolicy.from_mapping(policy.to_dict())
    assert roundtrip == policy
    assert policy.allowed_instruments == ("BTC-USDT-SWAP", "ETH-USDT-SWAP")

    snap = RiskAccountSnapshot(equity_usdt=Decimal("10000"), quote_age_seconds=2.0, account_age_seconds=3.0)
    ok_order = RiskOrderContext(
        "BTC-USDT-SWAP",
        is_reduce_only=False,
        notional_usdt=Decimal("250"),
        has_stop_loss=True,
        leverage=Decimal("3"),
    )
    assert evaluate_risk(policy, ok_order, snap, source="ai_autonomous").allowed

    over_ai_budget = RiskOrderContext(
        "BTC-USDT-SWAP",
        is_reduce_only=False,
        notional_usdt=Decimal("500"),
        has_stop_loss=True,
        leverage=Decimal("3"),
    )
    assert evaluate_risk(policy, over_ai_budget, snap, source="ai_autonomous").code == "AI_AUTONOMOUS_BUDGET_LIMIT"
    assert evaluate_risk(policy, over_ai_budget, snap, source="strategy").allowed

    over_lev = RiskOrderContext(
        "BTC-USDT-SWAP",
        is_reduce_only=False,
        notional_usdt=Decimal("200"),
        has_stop_loss=True,
        leverage=Decimal("10"),
    )
    assert evaluate_risk(policy, over_lev, snap, source="strategy").code == "MAX_LEVERAGE_LIMIT"

    not_whitelisted = RiskOrderContext(
        "SOL-USDT-SWAP",
        is_reduce_only=False,
        notional_usdt=Decimal("200"),
        has_stop_loss=True,
    )
    assert evaluate_risk(policy, not_whitelisted, snap, source="strategy").code == "INSTRUMENT_NOT_ALLOWED"

    stale = RiskAccountSnapshot(equity_usdt=Decimal("10000"), quote_age_seconds=30.0)
    assert evaluate_risk(policy, ok_order, stale, source="strategy").code == "STALE_QUOTE"
