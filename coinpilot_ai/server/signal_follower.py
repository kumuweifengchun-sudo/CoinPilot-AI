"""云端多频道 Telegram 公开信号监控与 OKX 自动跟单引擎。

设计原则：
1. 默认模拟盘（demo）运行，默认仅监控并跟随 BTC-USDT-SWAP 与 ETH-USDT-SWAP，支持多频道热配置；
2. 首次启动仅记录最新消息 ID 作为基线水位线，严禁重放历史旧信号下单；
3. 支持任意杠杆跟随（默认不设人为杠杆上限，仅受交易所合约规格及账户 RiskPolicy 约束）；
4. 首单默认按总权益 initial_margin_pct（默认 50%）作为保证金开仓，后续加/减仓按源仓位变化比例跟随；
5. 全程使用 Decimal 精度计算、确定性幂等 client_id、兜底硬止损保护与全局一键急停联动；
6. 复用 StorageProtocol 的 records 表持久化频道配置、游标、追踪持仓与事件日志，零 schema 迁移。
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP
import hashlib
import logging
import re
import time
from typing import Literal

import httpx

from coinpilot_ai.research.evaluator import Environment
from coinpilot_ai.trading.models import (
    OrderDraft,
    contract_unit,
    contracts_to_notional,
    format_notional_u,
    instrument_id,
    notional_to_contracts,
    number,
)

from .config import ServerConfig
from .db import StorageProtocol, json_safe
from .execution import ACTIVE_STATUSES, ExecutionEngine
from .okx_private import OkxApiError
from .tg_signals import (
    MarginModeKind,
    ParsedPositionSnapshot,
    ParsedTradeSignal,
    ParserKind,
    SideKind,
    normalize_channel_username,
    parse_channel_message,
    parse_public_channel_html,
    resolve_okx_instrument,
)

logger = logging.getLogger(__name__)

_SCOPE_GLOBAL = "global"
_KIND_CHANNEL = "signal_channel"
_KIND_STATE = "signal_channel_state"
_KIND_POS = "signal_follow_pos"
_KIND_EVENT = "signal_follow_event"
_KIND_LOG = "signal_event_log"

_CHANNEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_DEFAULT_ALLOWED_SYMBOLS: tuple[str, ...] = ("BTC-USDT-SWAP", "ETH-USDT-SWAP")

SizingMode = Literal["account_equity", "fixed_budget"]
HtmlFetcher = Callable[[str], Awaitable[str]]


def _exec_scope(env: Environment) -> str:
    return f"exec:{env}"


def _decimal_or_zero(value: object) -> Decimal:
    if value in (None, ""):
        return Decimal(0)
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)
    return parsed if parsed.is_finite() else Decimal(0)


def _optional_decimal(value: object, label: str, *, positive: bool = True) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return number(value, label, positive=positive)


def _parse_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"无效的布尔配置值：{value!r}")


def _parse_int(value: object, default: int, *, minimum: int, maximum: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{label} 须在 {minimum}—{maximum} 之间")
    return parsed


def _parse_str_tuple(raw: object, *, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    if raw is None:
        return default
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace("，", ",").split(",")]
        return tuple(dict.fromkeys(p for p in parts if p))
    if isinstance(raw, (list, tuple)):
        return tuple(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))
    raise ValueError("列表配置格式无效")


def _parse_symbol_tuple(raw: object, *, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None:
        return default
    items = _parse_str_tuple(raw, default=())
    normalized: list[str] = []
    for item in items:
        sym = instrument_id(item)
        if sym not in normalized:
            normalized.append(sym)
    return tuple(normalized)


def _round_tick(price: Decimal, tick_sz: object) -> Decimal:
    step = number(tick_sz, "价格步长", positive=True)
    steps = (price / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    aligned = steps * step
    return aligned if aligned > 0 else step


def _floor_lot(qty: Decimal, lot_sz: object) -> Decimal:
    step = number(lot_sz, "数量步长", positive=True)
    return (qty / step).to_integral_value(rounding=ROUND_FLOOR) * step


def _deterministic_client_id(channel_id: str, idem_key: str, tag: str) -> str:
    digest = hashlib.sha256(f"{channel_id}:{idem_key}:{tag}".encode("utf-8")).hexdigest()[:24]
    return f"sf{digest}"


def _format_leverage(value: Decimal) -> str:
    if value == value.to_integral_value():
        return str(int(value))
    return format(value.normalize(), "f")


def _extract_side_position(
    positions: list[dict[str, object]],
    inst_id: str,
    margin_mode: str,
    side: SideKind,
) -> tuple[Decimal, Decimal, Decimal] | None:
    """提取指定合约、保证金模式与方向的实时持仓：(持仓张数, 可平张数, 开仓均价)。"""
    for pos in positions:
        if pos.get("instId") != inst_id:
            continue
        if margin_mode and pos.get("mgnMode") not in (None, "", margin_mode):
            continue
        raw_sz = _decimal_or_zero(pos.get("pos"))
        if raw_sz == 0:
            continue
        pos_side = str(pos.get("posSide") or "net")
        if pos_side == "net":
            detected: SideKind = "long" if raw_sz > 0 else "short"
        elif pos_side in ("long", "short"):
            detected = pos_side
        else:
            continue
        if detected != side:
            continue
        total = abs(raw_sz)
        avail_raw = pos.get("availPos")
        avail = abs(_decimal_or_zero(avail_raw)) if avail_raw not in (None, "") else total
        avg_px = _decimal_or_zero(pos.get("avgPx") or pos.get("markPx") or "0")
        return total, avail, avg_px
    return None


@dataclass(frozen=True)
class SignalChannelConfig:
    """单个 Telegram 公开信号频道的监控与跟单配置。"""

    channel_id: str
    channel: str
    name: str
    enabled: bool = True
    env: Environment = "demo"
    parser: ParserKind = "auto"
    account_filters: tuple[str, ...] = ()
    allowed_symbols: tuple[str, ...] = _DEFAULT_ALLOWED_SYMBOLS
    ignore_forwarded: bool = True
    poll_interval_seconds: int = 10
    initial_margin_pct: Decimal = Decimal("50")
    max_margin_pct: Decimal = Decimal("90")
    sizing_mode: SizingMode = "account_equity"
    budget_usdt: Decimal | None = None
    follow_leverage: bool = True
    fallback_leverage: Decimal = Decimal("10")
    max_leverage_cap: Decimal | None = None
    skip_leverage_above: Decimal | None = None
    stop_loss_pct: Decimal = Decimal("5.0")
    max_signal_age_seconds: int = 300
    max_slippage_bps: Decimal | None = None
    enter_on_add_if_flat: bool = False
    snapshot_close_fallback: bool = True
    margin_mode: MarginModeKind | None = None

    def __post_init__(self) -> None:
        if not _CHANNEL_ID_RE.fullmatch(self.channel_id):
            raise ValueError(f"无效的 channel_id：{self.channel_id!r}（仅允许小写字母、数字、下划线和短横线）")
        norm_channel = normalize_channel_username(self.channel)
        object.__setattr__(self, "channel", norm_channel)
        if not self.name.strip():
            object.__setattr__(self, "name", norm_channel)
        if self.env not in ("demo", "live"):
            raise ValueError(f"不支持的交易环境：{self.env}")
        if self.parser not in ("auto", "aoying", "liuyuan"):
            raise ValueError(f"不支持的解析器类型：{self.parser}")
        if not 5 <= self.poll_interval_seconds <= 300:
            raise ValueError("轮询间隔须在 5—300 秒之间")
        if not Decimal(0) < self.initial_margin_pct <= Decimal(95):
            raise ValueError("首单保证金比例须在 (0, 95]% 之间")
        if not self.initial_margin_pct <= self.max_margin_pct <= Decimal(98):
            raise ValueError("累计保证金上限须不小于首单比例且不超过 98%")
        if self.sizing_mode not in ("account_equity", "fixed_budget"):
            raise ValueError(f"不支持的计仓模式：{self.sizing_mode}")
        if self.budget_usdt is not None and self.budget_usdt <= 0:
            raise ValueError("本金预算（USDT）必须大于 0")
        if self.sizing_mode == "fixed_budget" and self.budget_usdt is None:
            raise ValueError("固定本金预算模式必须填写大于 0 的 budget_usdt")
        if not Decimal(0) < self.fallback_leverage <= Decimal(125):
            raise ValueError("默认杠杆须在 (0, 125] 之间")
        if self.max_leverage_cap is not None and not Decimal(0) < self.max_leverage_cap <= Decimal(125):
            raise ValueError("杠杆上限须在 (0, 125] 之间")
        if self.skip_leverage_above is not None and not Decimal(0) < self.skip_leverage_above <= Decimal(125):
            raise ValueError("跳过杠杆阈值须在 (0, 125] 之间")
        if not Decimal(0) < self.stop_loss_pct <= Decimal(50):
            raise ValueError("兜底止损百分比须在 (0, 50]% 之间")
        if not 10 <= self.max_signal_age_seconds <= 86400:
            raise ValueError("信号有效期须在 10—86400 秒之间")
        if self.max_slippage_bps is not None and self.max_slippage_bps <= 0:
            raise ValueError("滑点上限须为正数")
        if self.margin_mode is not None and self.margin_mode not in ("cross", "isolated"):
            raise ValueError("保证金模式须为 cross、isolated 或空")

    def to_dict(self) -> dict[str, object]:
        return {
            "channel_id": self.channel_id,
            "channel": self.channel,
            "name": self.name,
            "enabled": self.enabled,
            "env": self.env,
            "parser": self.parser,
            "account_filters": list(self.account_filters),
            "allowed_symbols": list(self.allowed_symbols),
            "ignore_forwarded": self.ignore_forwarded,
            "poll_interval_seconds": self.poll_interval_seconds,
            "initial_margin_pct": str(self.initial_margin_pct),
            "max_margin_pct": str(self.max_margin_pct),
            "sizing_mode": self.sizing_mode,
            "budget_usdt": str(self.budget_usdt) if self.budget_usdt is not None else None,
            "follow_leverage": self.follow_leverage,
            "fallback_leverage": str(self.fallback_leverage),
            "max_leverage_cap": str(self.max_leverage_cap) if self.max_leverage_cap is not None else None,
            "skip_leverage_above": str(self.skip_leverage_above) if self.skip_leverage_above is not None else None,
            "stop_loss_pct": str(self.stop_loss_pct),
            "max_signal_age_seconds": self.max_signal_age_seconds,
            "max_slippage_bps": str(self.max_slippage_bps) if self.max_slippage_bps is not None else None,
            "enter_on_add_if_flat": self.enter_on_add_if_flat,
            "snapshot_close_fallback": self.snapshot_close_fallback,
            "margin_mode": self.margin_mode,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object], *, channel_id_override: str | None = None) -> SignalChannelConfig:
        raw_channel = str(raw.get("channel") or raw.get("url") or "").strip()
        if not raw_channel:
            raise ValueError("请提供 Telegram 公开频道地址或用户名（例如 https://t.me/heyue151 或 heyue151）")
        norm_channel = normalize_channel_username(raw_channel)
        cid_raw = (channel_id_override or str(raw.get("channel_id") or "")).strip().lower()
        cid = cid_raw or norm_channel
        raw_env = str(raw.get("env") or "demo").strip().lower()
        env: Environment = "live" if raw_env == "live" else "demo"
        if raw_env not in ("demo", "live"):
            raise ValueError(f"不支持的交易环境：{raw_env}")
        raw_parser = str(raw.get("parser") or "auto").strip().lower()
        if raw_parser not in ("auto", "aoying", "liuyuan"):
            raise ValueError(f"不支持的解析器类型：{raw_parser}")
        parser: ParserKind = "aoying" if raw_parser == "aoying" else "liuyuan" if raw_parser == "liuyuan" else "auto"

        raw_margin_mode = raw.get("margin_mode")
        margin_mode: MarginModeKind | None = None
        if raw_margin_mode not in (None, ""):
            mm_str = str(raw_margin_mode).strip().lower()
            if mm_str not in ("cross", "isolated"):
                raise ValueError("保证金模式须为 cross、isolated 或空")
            margin_mode = "isolated" if mm_str == "isolated" else "cross"

        init_pct = _optional_decimal(raw.get("initial_margin_pct"), "首单保证金比例")
        if init_pct is None:
            init_pct = Decimal("50")
        max_pct = _optional_decimal(raw.get("max_margin_pct"), "累计保证金上限")
        if max_pct is None:
            max_pct = max(init_pct, Decimal("90"))
        fallback_lev = _optional_decimal(raw.get("fallback_leverage"), "默认杠杆")
        if fallback_lev is None:
            fallback_lev = Decimal("10")
        sl_pct = _optional_decimal(raw.get("stop_loss_pct"), "兜底止损百分比")
        if sl_pct is None:
            sl_pct = Decimal("5.0")

        raw_sizing_mode = str(raw.get("sizing_mode") or "account_equity").strip().lower()
        if raw_sizing_mode not in ("account_equity", "fixed_budget"):
            raise ValueError(f"不支持的计仓模式：{raw_sizing_mode}")
        sizing_mode: SizingMode = "fixed_budget" if raw_sizing_mode == "fixed_budget" else "account_equity"

        return cls(
            channel_id=cid,
            channel=norm_channel,
            name=str(raw.get("name") or norm_channel).strip(),
            enabled=_parse_bool(raw.get("enabled"), True),
            env=env,
            parser=parser,
            account_filters=_parse_str_tuple(raw.get("account_filters"), default=()),
            allowed_symbols=_parse_symbol_tuple(raw.get("allowed_symbols"), default=_DEFAULT_ALLOWED_SYMBOLS),
            ignore_forwarded=_parse_bool(raw.get("ignore_forwarded"), True),
            poll_interval_seconds=_parse_int(
                raw.get("poll_interval_seconds"), 10, minimum=5, maximum=300, label="轮询间隔"
            ),
            initial_margin_pct=init_pct,
            max_margin_pct=max_pct,
            sizing_mode=sizing_mode,
            budget_usdt=_optional_decimal(raw.get("budget_usdt"), "本金预算 (USDT)"),
            follow_leverage=_parse_bool(raw.get("follow_leverage"), True),
            fallback_leverage=fallback_lev,
            max_leverage_cap=_optional_decimal(raw.get("max_leverage_cap"), "杠杆上限"),
            skip_leverage_above=_optional_decimal(raw.get("skip_leverage_above"), "跳过杠杆阈值"),
            stop_loss_pct=sl_pct,
            max_signal_age_seconds=_parse_int(
                raw.get("max_signal_age_seconds"), 300, minimum=10, maximum=86400, label="信号有效期"
            ),
            max_slippage_bps=_optional_decimal(raw.get("max_slippage_bps"), "滑点上限"),
            enter_on_add_if_flat=_parse_bool(raw.get("enter_on_add_if_flat"), False),
            snapshot_close_fallback=_parse_bool(raw.get("snapshot_close_fallback"), True),
            margin_mode=margin_mode,
        )


def default_channel_config_for(username: str) -> SignalChannelConfig:
    """为环境变量指定的默认频道构造初始配置。"""
    norm = normalize_channel_username(username)
    if norm == "heyue151":
        return SignalChannelConfig(
            channel_id="heyue151",
            channel="heyue151",
            name="熬鹰币安实盘 (heyue151)",
            enabled=True,
            env="demo",
            parser="auto",
            account_filters=("熬鹰币安实盘",),
            allowed_symbols=_DEFAULT_ALLOWED_SYMBOLS,
            ignore_forwarded=True,
            poll_interval_seconds=10,
            initial_margin_pct=Decimal("50"),
            max_margin_pct=Decimal("90"),
            follow_leverage=True,
            fallback_leverage=Decimal("10"),
            max_leverage_cap=None,
            stop_loss_pct=Decimal("5.0"),
            max_signal_age_seconds=300,
            max_slippage_bps=None,
            enter_on_add_if_flat=False,
            margin_mode=None,
        )
    return SignalChannelConfig(
        channel_id=norm,
        channel=norm,
        name=norm,
        enabled=True,
        env="demo",
        parser="auto",
        account_filters=(),
        allowed_symbols=_DEFAULT_ALLOWED_SYMBOLS,
        ignore_forwarded=True,
        poll_interval_seconds=10,
        initial_margin_pct=Decimal("50"),
        max_margin_pct=Decimal("90"),
        follow_leverage=True,
        fallback_leverage=Decimal("10"),
        max_leverage_cap=None,
        stop_loss_pct=Decimal("5.0"),
    )


def _empty_state() -> dict[str, object]:
    return {
        "initialized": False,
        "last_message_id": 0,
        "last_poll_at": 0.0,
        "last_ok_at": 0.0,
        "last_error": "",
        "messages_seen": 0,
        "signals_processed": 0,
        "trades_executed": 0,
        "last_signal_summary": "",
        "last_snapshot_hash": "",
    }


_UNPARSED_SYMBOL_KEYWORDS = ("USDT", "永续", "BTC", "ETH")
_UNPARSED_ACTION_KEYWORDS = ("开仓", "平仓", "加仓", "减仓", "做多", "做空", "持仓")


def _looks_like_unparsed_trade_message(text: str) -> bool:
    if not text:
        return False
    upper = text.upper()
    has_sym = any(k in upper for k in _UNPARSED_SYMBOL_KEYWORDS)
    has_act = any(k in text for k in _UNPARSED_ACTION_KEYWORDS)
    return has_sym and has_act


def _pos_key(channel_id: str, inst: str, side: SideKind) -> str:
    return f"{channel_id}:{inst}:{side}"


class SignalFollowerManager:
    """管理多个公开 Telegram 信号频道的轮询调度、解析、过滤与受控自动跟单。"""

    def __init__(
        self,
        store: StorageProtocol,
        engine: ExecutionEngine,
        config: ServerConfig,
        *,
        fetcher: HtmlFetcher | None = None,
    ) -> None:
        self.store = store
        self.engine = engine
        self.config = config
        self._fetcher = fetcher
        self._http: httpx.AsyncClient | None = None
        self._enabled = bool(config.signal_follow_enabled)
        self._default_poll_seconds = max(5, min(int(config.signal_poll_seconds), 300))
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._channel_locks: dict[str, asyncio.Lock] = {}
        self._next_poll_at: dict[str, float] = {}
        self._next_reconcile_at: float = 0.0
        self._last_cycle_at: float = 0.0

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _lock_for(self, channel_id: str) -> asyncio.Lock:
        lock = self._channel_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._channel_locks[channel_id] = lock
        return lock

    def ensure_default_channels(self) -> list[dict[str, object]]:
        """当数据库尚无频道配置时，按环境变量初始化默认监控频道（如 heyue151）。"""
        existing = self.store.list_records(_KIND_CHANNEL, _SCOPE_GLOBAL, 200)
        if existing:
            return self.list_channels()
        for raw_name in self.config.default_signal_channels:
            cleaned = raw_name.strip()
            if not cleaned or cleaned.lower() in ("none", "off", "false"):
                continue
            try:
                cfg = default_channel_config_for(cleaned)
            except ValueError as exc:
                logger.warning("跳过无效默认信号频道 %r：%s", cleaned, exc)
                continue
            self.store.put_record(_KIND_CHANNEL, cfg.channel_id, cfg.to_dict(), _SCOPE_GLOBAL)
            self.store.put_record(_KIND_STATE, cfg.channel_id, _empty_state(), _SCOPE_GLOBAL)
        return self.list_channels()

    # ------------------------------------------------------------------
    # 后台调度生命周期
    # ------------------------------------------------------------------

    def start(self) -> None:
        if not self._enabled or (self._task is not None and not self._task.done()):
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="coinpilot-signal-follower")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def reconfigure_runtime(self, *, signal_follow_enabled: bool, signal_poll_seconds: int) -> None:
        self._enabled = bool(signal_follow_enabled)
        self._default_poll_seconds = max(5, min(int(signal_poll_seconds), 300))
        if self._enabled:
            self.start()
        elif self._task is not None:
            self._stop_event.set()
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            now_mono = time.monotonic()
            try:
                channels = await asyncio.to_thread(self._load_all_configs)
                for cfg in channels:
                    if not cfg.enabled:
                        continue
                    due = self._next_poll_at.get(cfg.channel_id, 0.0)
                    if now_mono < due:
                        continue
                    self._next_poll_at[cfg.channel_id] = now_mono + float(cfg.poll_interval_seconds)
                    try:
                        await self.poll_channel(cfg.channel_id)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("信号频道 %s 轮询异常：%s", cfg.channel_id, exc)
                if now_mono >= self._next_reconcile_at:
                    self._next_reconcile_at = now_mono + 15.0
                    for env_name in ("demo", "live"):
                        typed_env: Environment = env_name
                        try:
                            await self.reconcile_positions(typed_env)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            logger.warning("跟单持仓定时对账异常 (%s)：%s", typed_env, exc)
                self._last_cycle_at = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("信号跟单主循环异常：%s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

    def status(self) -> dict[str, object]:
        channels = self._load_all_configs()
        return {
            "enabled": self._enabled,
            "running": self.running,
            "default_poll_seconds": self._default_poll_seconds,
            "channels_total": len(channels),
            "channels_enabled": sum(1 for c in channels if c.enabled),
            "last_cycle_at": self._last_cycle_at,
        }

    # ------------------------------------------------------------------
    # 频道 CRUD 与查询
    # ------------------------------------------------------------------

    def _load_all_configs(self) -> list[SignalChannelConfig]:
        rows = self.store.list_records(_KIND_CHANNEL, _SCOPE_GLOBAL, 200)
        configs: list[SignalChannelConfig] = []
        for key, body in rows:
            try:
                configs.append(SignalChannelConfig.from_mapping(body, channel_id_override=key))
            except ValueError as exc:
                logger.warning("忽略损坏的信号频道配置 %s：%s", key, exc)
        return configs

    def _get_state(self, channel_id: str) -> dict[str, object]:
        raw = self.store.get_record(_KIND_STATE, channel_id, _SCOPE_GLOBAL)
        base = _empty_state()
        if raw is not None:
            base.update(raw)
        return base

    def _save_state(self, channel_id: str, state: Mapping[str, object]) -> None:
        encoded = json_safe(state)
        assert isinstance(encoded, dict)
        self.store.put_record(_KIND_STATE, channel_id, encoded, _SCOPE_GLOBAL)

    def get_channel_config(self, channel_id: str) -> SignalChannelConfig | None:
        clean = channel_id.strip().lower()
        raw = self.store.get_record(_KIND_CHANNEL, clean, _SCOPE_GLOBAL)
        if raw is None:
            return None
        return SignalChannelConfig.from_mapping(raw, channel_id_override=clean)

    def get_channel(self, channel_id: str) -> dict[str, object] | None:
        cfg = self.get_channel_config(channel_id)
        if cfg is None:
            return None
        state = self._get_state(cfg.channel_id)
        return {**cfg.to_dict(), "state": state}

    def list_channels(self) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        for cfg in self._load_all_configs():
            items.append({**cfg.to_dict(), "state": self._get_state(cfg.channel_id)})
        return items

    def upsert_channel(self, raw: Mapping[str, object], *, channel_id_override: str | None = None) -> dict[str, object]:
        cfg = SignalChannelConfig.from_mapping(raw, channel_id_override=channel_id_override)
        self.store.put_record(_KIND_CHANNEL, cfg.channel_id, cfg.to_dict(), _SCOPE_GLOBAL)
        if self.store.get_record(_KIND_STATE, cfg.channel_id, _SCOPE_GLOBAL) is None:
            self.store.put_record(_KIND_STATE, cfg.channel_id, _empty_state(), _SCOPE_GLOBAL)
        self._next_poll_at[cfg.channel_id] = 0.0
        return {**cfg.to_dict(), "state": self._get_state(cfg.channel_id)}

    def update_channel(self, channel_id: str, patch: Mapping[str, object]) -> dict[str, object]:
        clean = channel_id.strip().lower()
        current = self.store.get_record(_KIND_CHANNEL, clean, _SCOPE_GLOBAL)
        if current is None:
            raise ValueError(f"信号频道不存在：{channel_id}")
        merged = dict(current)
        for k, v in patch.items():
            if k == "channel_id":
                continue
            merged[k] = v
        # 切换目标频道用户名时重置基线，避免新频道旧消息被当成已读或误追
        old_channel = str(current.get("channel") or "").lower()
        cfg = SignalChannelConfig.from_mapping(merged, channel_id_override=clean)
        self.store.put_record(_KIND_CHANNEL, cfg.channel_id, cfg.to_dict(), _SCOPE_GLOBAL)
        if cfg.channel != old_channel:
            self.store.put_record(_KIND_STATE, cfg.channel_id, _empty_state(), _SCOPE_GLOBAL)
        self._next_poll_at[cfg.channel_id] = 0.0
        return {**cfg.to_dict(), "state": self._get_state(cfg.channel_id)}

    def delete_channel(self, channel_id: str) -> bool:
        clean = channel_id.strip().lower()
        self._next_poll_at.pop(clean, None)
        self._channel_locks.pop(clean, None)
        deleted = self.store.delete_record(_KIND_CHANNEL, clean, _SCOPE_GLOBAL)
        self.store.delete_record(_KIND_STATE, clean, _SCOPE_GLOBAL)
        return deleted

    def list_events(self, *, channel_id: str | None = None, limit: int = 50) -> list[dict[str, object]]:
        rows = self.store.list_records(_KIND_LOG, _SCOPE_GLOBAL, max(limit * 3, 150))
        out: list[dict[str, object]] = []
        clean_cid = channel_id.strip().lower() if channel_id else None
        for key, body in rows:
            if clean_cid and str(body.get("channel_id") or "") != clean_cid:
                continue
            out.append({"id": key, **body})
            if len(out) >= limit:
                break
        return out

    def list_positions(self, env: Environment) -> list[dict[str, object]]:
        rows = self.store.list_records(_KIND_POS, _exec_scope(env), 200)
        return [{"key": key, **body} for key, body in rows]

    async def pause_env_channels(self, env: Environment, reason: str = "") -> list[str]:
        """当指定环境触发全局急停时，自动暂停绑定到该环境的全部跟单频道。"""
        paused: list[str] = []
        for cfg in await asyncio.to_thread(self._load_all_configs):
            if cfg.env == env and cfg.enabled:
                updated = replace(cfg, enabled=False)
                await asyncio.to_thread(
                    self.store.put_record, _KIND_CHANNEL, cfg.channel_id, updated.to_dict(), _SCOPE_GLOBAL
                )
                state = await asyncio.to_thread(self._get_state, cfg.channel_id)
                state["last_error"] = reason.strip() or "已随全局急停自动暂停"
                await asyncio.to_thread(self._save_state, cfg.channel_id, state)
                paused.append(cfg.channel_id)
        return paused

    # ------------------------------------------------------------------
    # HTML 拉取与日志
    # ------------------------------------------------------------------

    async def _fetch_html(self, channel: str) -> str:
        if self._fetcher is not None:
            return await self._fetcher(channel)
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(12.0),
                follow_redirects=True,
                headers={"User-Agent": _USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
            )
        url = f"https://t.me/s/{channel}"
        resp = await self._http.get(url)
        resp.raise_for_status()
        return resp.text

    async def _record_log(
        self,
        *,
        channel_id: str,
        env: Environment,
        status: str,
        reason: str,
        signal: ParsedTradeSignal | None = None,
        instrument: str = "",
        order: Mapping[str, object] | None = None,
        push_telegram: bool = False,
        level: Literal["info", "warning", "critical"] = "info",
    ) -> dict[str, object]:
        entry = json_safe({
            "time": time.time(),
            "channel_id": channel_id,
            "env": env,
            "status": status,
            "reason": reason,
            "instrument": instrument,
            "signal": signal.to_dict() if signal is not None else None,
            "order": dict(order) if order is not None else None,
        })
        assert isinstance(entry, dict)
        log_id = await asyncio.to_thread(self.store.append_record, _KIND_LOG, entry, _SCOPE_GLOBAL)
        if push_telegram:
            title = f"信号跟单 [{channel_id}] · {status}"
            if instrument:
                title = f"信号跟单 [{channel_id}] · {instrument} ({status})"
            await self.engine.notifier.emit(
                env=env,
                event_type="signal_follow",
                title=title,
                message=reason,
                level=level,
                data={"channel_id": channel_id, "instrument": instrument, "status": status},
                push_telegram=True,
            )
        return {"id": log_id, **entry}

    async def _load_live_instruments(self) -> dict[str, dict[str, object]]:
        specs = await asyncio.to_thread(self.store.list_instruments)
        if not specs:
            fetched = await self.engine.public_client.fetch_swap_instruments()
            if fetched:
                await asyncio.to_thread(self.store.upsert_instruments, fetched)
                specs = fetched
        return {str(s["instId"]).upper(): dict(s) for s in specs if isinstance(s.get("instId"), str)}

    async def _ensure_spec(self, inst: str) -> dict[str, object]:
        spec = await asyncio.to_thread(self.store.get_instrument, inst)
        if spec is not None:
            return spec
        specs = await self.engine.public_client.fetch_swap_instruments()
        if specs:
            await asyncio.to_thread(self.store.upsert_instruments, specs)
        spec = await asyncio.to_thread(self.store.get_instrument, inst)
        if spec is None:
            raise ValueError(f"未找到 OKX 合约规格：{inst}")
        return spec

    # ------------------------------------------------------------------
    # 单频道轮询与 dry_run 预览
    # ------------------------------------------------------------------

    async def poll_channel(self, channel_id: str, *, dry_run: bool = False) -> dict[str, object]:
        clean = channel_id.strip().lower()
        async with self._lock_for(clean):
            cfg = await asyncio.to_thread(self.get_channel_config, clean)
            if cfg is None:
                raise ValueError(f"信号频道不存在：{channel_id}")
            state = await asyncio.to_thread(self._get_state, clean)
            now = time.time()

            try:
                html = await self._fetch_html(cfg.channel)
            except Exception as exc:
                err_msg = f"拉取 t.me/s/{cfg.channel} 失败：{type(exc).__name__}: {exc}"
                if not dry_run:
                    state["last_poll_at"] = now
                    state["last_error"] = err_msg
                    await asyncio.to_thread(self._save_state, clean, state)
                raise RuntimeError(err_msg) from exc

            messages = parse_public_channel_html(cfg.channel, html)
            if dry_run:
                instruments_map = await self._load_live_instruments()
                preview_signals: list[dict[str, object]] = []
                latest_snapshot: dict[str, object] | None = None
                for msg in messages:
                    parsed = parse_channel_message(
                        msg, parser=cfg.parser, ignore_forwarded=cfg.ignore_forwarded
                    )
                    for sig in parsed.signals:
                        resolved = resolve_okx_instrument(sig.raw_symbol, instruments_map)
                        account_ok = not cfg.account_filters or sig.account in cfg.account_filters
                        symbol_ok = resolved is not None and (
                            not cfg.allowed_symbols or resolved in cfg.allowed_symbols
                        )
                        preview_signals.append({
                            **sig.to_dict(),
                            "resolved_instrument": resolved,
                            "matched_filters": bool(account_ok and symbol_ok),
                        })
                    if parsed.snapshot is not None:
                        latest_snapshot = _serialize_snapshot(parsed.snapshot)
                recent_messages = [
                    {
                        "message_id": m.message_id,
                        "sent_at": m.sent_at,
                        "text": m.text,
                        "edited": m.edited,
                        "forwarded": m.forwarded,
                    }
                    for m in reversed(messages[-20:])
                ]
                return {
                    "channel_id": clean,
                    "channel": cfg.channel,
                    "dry_run": True,
                    "messages_count": len(messages),
                    "latest_message_id": max((m.message_id for m in messages), default=0),
                    "recent_messages": recent_messages,
                    "signals": preview_signals[-20:],
                    "latest_snapshot": latest_snapshot,
                }

            state["last_poll_at"] = now
            state["last_ok_at"] = now
            state["last_error"] = ""

            if not messages:
                await asyncio.to_thread(self._save_state, clean, state)
                return {
                    "channel_id": clean,
                    "initialized": bool(state.get("initialized")),
                    "new_messages": 0,
                    "results": [],
                }

            # 首次运行仅建立基线水位线，绝不重放历史消息下单
            if not state.get("initialized"):
                max_id = max(m.message_id for m in messages)
                last_snap_hash = ""
                for msg in messages:
                    parsed = parse_channel_message(
                        msg, parser=cfg.parser, ignore_forwarded=cfg.ignore_forwarded
                    )
                    if parsed.snapshot is not None:
                        last_snap_hash = parsed.snapshot.content_hash
                state["initialized"] = True
                state["last_message_id"] = max_id
                state["messages_seen"] = int(str(state.get("messages_seen") or 0)) + len(messages)
                state["last_snapshot_hash"] = last_snap_hash
                state["last_signal_summary"] = f"已建立基线水位线 #{max_id}"
                await asyncio.to_thread(self._save_state, clean, state)
                await self._record_log(
                    channel_id=clean,
                    env=cfg.env,
                    status="baseline_initialized",
                    reason=(
                        f"已启动频道监控 t.me/{cfg.channel}（环境={cfg.env}，"
                        f"监控币种={','.join(cfg.allowed_symbols) or '全部'}，"
                        f"首单={cfg.initial_margin_pct}%），基线消息 #{max_id}，不重放历史信号。"
                    ),
                    push_telegram=True,
                )
                return {
                    "channel_id": clean,
                    "initialized": True,
                    "baseline_message_id": max_id,
                    "new_messages": 0,
                    "results": [],
                }

            last_id = int(str(state.get("last_message_id") or 0))
            new_messages = [m for m in messages if m.message_id > last_id]
            if not new_messages:
                await asyncio.to_thread(self._save_state, clean, state)
                return {
                    "channel_id": clean,
                    "initialized": True,
                    "new_messages": 0,
                    "results": [],
                }

            instruments_map = await self._load_live_instruments()
            results: list[dict[str, object]] = []
            for msg in new_messages:
                parsed = parse_channel_message(
                    msg, parser=cfg.parser, ignore_forwarded=cfg.ignore_forwarded
                )
                for sig in parsed.signals:
                    try:
                        res = await self._process_signal(cfg, sig, instruments_map)
                    except Exception as exc:
                        logger.warning("处理信号 #%s (%s) 异常：%s", sig.message_id, clean, exc)
                        res = await self._record_log(
                            channel_id=cfg.channel_id,
                            env=cfg.env,
                            status="failed_signal_error",
                            reason=f"信号 #{sig.message_id} 处理异常：{exc}",
                            signal=sig,
                            push_telegram=True,
                            level="warning",
                        )
                    results.append(res)
                    state["signals_processed"] = int(str(state.get("signals_processed") or 0)) + 1
                    if res.get("status") in ("filled", "live", "partially_filled", "updated"):
                        state["trades_executed"] = int(str(state.get("trades_executed") or 0)) + 1
                    state["last_signal_summary"] = (
                        f"#{sig.message_id} {sig.account} {sig.event} {sig.raw_symbol} {sig.side} -> {res.get('status')}"
                    )
                if parsed.snapshot is not None:
                    state["last_snapshot_hash"] = parsed.snapshot.content_hash
                    try:
                        snap_results = await self._reconcile_snapshot(cfg, parsed.snapshot, instruments_map)
                    except Exception as exc:
                        logger.warning("核对持仓快照 #%s (%s) 异常：%s", msg.message_id, clean, exc)
                        snap_results = [
                            await self._record_log(
                                channel_id=cfg.channel_id,
                                env=cfg.env,
                                status="failed_snapshot_reconcile",
                                reason=f"核对持仓快照 #{msg.message_id} 异常：{exc}",
                                push_telegram=True,
                                level="warning",
                            )
                        ]
                    results.extend(snap_results)
                elif (
                    not parsed.signals
                    and not (cfg.ignore_forwarded and msg.forwarded)
                    and _looks_like_unparsed_trade_message(msg.text)
                ):
                    snippet = msg.text.replace("\n", " ")[:200]
                    await self._record_log(
                        channel_id=cfg.channel_id,
                        env=cfg.env,
                        status="unparsed_trade_message",
                        reason=f"检测到疑似交易消息 #{msg.message_id} 未能识别（对方可能调整了文案模板）：{snippet}",
                        push_telegram=True,
                        level="warning",
                    )
                    results.append({
                        "status": "unparsed_trade_message",
                        "message_id": msg.message_id,
                        "snippet": snippet,
                    })
                # 每条消息处理完毕立即持久化游标，防止中途异常导致重复处理前面已执行的消息
                state["last_message_id"] = msg.message_id
                state["messages_seen"] = int(str(state.get("messages_seen") or 0)) + 1
                await asyncio.to_thread(self._save_state, clean, state)

            return {
                "channel_id": clean,
                "initialized": True,
                "new_messages": len(new_messages),
                "last_message_id": state["last_message_id"],
                "results": results,
            }

    # ------------------------------------------------------------------
    # 单信号过滤与执行状态机
    # ------------------------------------------------------------------

    def _compute_target_leverage(
        self,
        cfg: SignalChannelConfig,
        sig: ParsedTradeSignal,
        spec: Mapping[str, object],
    ) -> Decimal:
        target = sig.leverage if (cfg.follow_leverage and sig.leverage is not None and sig.leverage > 0) else cfg.fallback_leverage
        if cfg.max_leverage_cap is not None:
            target = min(target, cfg.max_leverage_cap)
        spec_max = _decimal_or_zero(spec.get("lever"))
        if spec_max > 0:
            target = min(target, spec_max)
        target = min(target, Decimal(125))
        if target < Decimal(1):
            target = Decimal(1)
        # OKX 永续合约杠杆通常取整数
        return target.quantize(Decimal("1"), rounding=ROUND_FLOOR) or Decimal(1)

    def _effective_base_equity(self, cfg: SignalChannelConfig, total_eq: Decimal) -> Decimal:
        """按本金预算与计仓模式返回有效计仓本金基数（非杠杆名义仓位）。"""
        if cfg.budget_usdt is not None:
            return min(total_eq, cfg.budget_usdt)
        return total_eq

    def _compute_stop_price(
        self,
        side: SideKind,
        ref_price: Decimal,
        stop_loss_pct: Decimal,
        tick_sz: object,
        *,
        leverage: Decimal | None = None,
    ) -> Decimal:
        effective_pct = stop_loss_pct
        if leverage is not None and leverage > 0:
            lev_cap_pct = Decimal("80") / leverage
            effective_pct = min(stop_loss_pct, lev_cap_pct)
        ratio = effective_pct / Decimal(100)
        raw_sl = ref_price * (Decimal(1) - ratio) if side == "long" else ref_price * (Decimal(1) + ratio)
        sl = _round_tick(raw_sl, tick_sz)
        step = number(tick_sz, "价格步长", positive=True)
        if side == "long" and sl >= ref_price:
            sl = max(step, ref_price - step)
        elif side == "short" and sl <= ref_price:
            sl = ref_price + step
        return sl

    async def _place_protection_stop(
        self,
        env: Environment,
        inst: str,
        side: SideKind,
        size: Decimal,
        margin_mode: MarginModeKind,
        sl_price: Decimal,
        pos_mode: str,
    ) -> str:
        body: dict[str, object] = {
            "instId": inst,
            "tdMode": margin_mode,
            "side": "sell" if side == "long" else "buy",
            "ordType": "conditional",
            "sz": str(size),
            "slTriggerPx": str(sl_price),
            "slOrdPx": "-1",
            "slTriggerPxType": "last",
        }
        if pos_mode == "long_short_mode":
            body["posSide"] = side
        else:
            body["reduceOnly"] = True
        try:
            resp = await self.engine.place_algo_order(env, body, source="signal_follow")
            return str(resp.get("algo_id") or "")
        except Exception as exc:
            logger.warning("信号跟单挂设保护止损失败 (%s %s)：%s", env, inst, exc)
            return ""

    async def _cancel_protection_safely(self, env: Environment, inst: str, algo_id: str | None) -> None:
        if not algo_id:
            return
        try:
            await self.engine.cancel_algo_orders(
                env, [{"instId": inst, "algoId": algo_id}], source="signal_follow"
            )
        except Exception as exc:
            logger.debug("信号跟单撤销旧保护单 %s 失败（可能已触发或撤销）：%s", algo_id, exc)

    async def _save_event_and_log(
        self,
        cfg: SignalChannelConfig,
        sig: ParsedTradeSignal,
        event_key: str,
        status: str,
        reason: str,
        *,
        instrument: str = "",
        order: Mapping[str, object] | None = None,
        push_telegram: bool = False,
        level: Literal["info", "warning", "critical"] = "info",
    ) -> dict[str, object]:
        record = json_safe({
            "status": status,
            "reason": reason,
            "channel_id": cfg.channel_id,
            "env": cfg.env,
            "instrument": instrument,
            "event": sig.event,
            "side": sig.side,
            "order": dict(order) if order is not None else None,
            "time": time.time(),
        })
        assert isinstance(record, dict)
        await asyncio.to_thread(self.store.put_record, _KIND_EVENT, event_key, record, _exec_scope(cfg.env))
        await self._record_log(
            channel_id=cfg.channel_id,
            env=cfg.env,
            status=status,
            reason=reason,
            signal=sig,
            instrument=instrument,
            order=order,
            push_telegram=push_telegram,
            level=level,
        )
        return record

    async def _process_signal(
        self,
        cfg: SignalChannelConfig,
        sig: ParsedTradeSignal,
        instruments_map: Mapping[str, Mapping[str, object]],
    ) -> dict[str, object]:
        env = cfg.env
        scope = _exec_scope(env)
        event_key = f"{cfg.channel_id}:{sig.idempotency_key}"

        existing = await asyncio.to_thread(self.store.get_record, _KIND_EVENT, event_key, scope)
        if existing is not None:
            return {"status": "duplicate", "reason": "信号已处理过", "event_key": event_key}

        # 1. 账号过滤
        if cfg.account_filters and sig.account not in cfg.account_filters:
            return await self._save_event_and_log(
                cfg, sig, event_key, "skipped_account", f"跳过非目标实盘账号：{sig.account}"
            )

        # 2. 合约映射与白名单过滤
        inst = resolve_okx_instrument(sig.raw_symbol, instruments_map)
        if inst is None:
            return await self._save_event_and_log(
                cfg, sig, event_key, "skipped_unsupported_symbol", f"OKX 暂不支持该永续合约：{sig.raw_symbol}"
            )
        if cfg.allowed_symbols and inst not in cfg.allowed_symbols:
            return await self._save_event_and_log(
                cfg, sig, event_key, "skipped_symbol_filter", f"已按白名单过滤品种：{inst}", instrument=inst
            )

        # 3. 新鲜度校验
        now = time.time()
        if sig.sent_at > 0 and (now - sig.sent_at) > cfg.max_signal_age_seconds:
            age = int(now - sig.sent_at)
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "skipped_stale_signal",
                f"信号已过期（延迟 {age}s > 上限 {cfg.max_signal_age_seconds}s），不追单",
                instrument=inst,
            )

        # 4. 全局急停检查
        policy = await asyncio.to_thread(self.engine.get_risk_policy, env)
        if policy.kill_switch:
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "blocked_kill_switch",
                f"环境 {env} 全局急停已激活，阻断跟单信号",
                instrument=inst,
                push_telegram=True,
                level="warning",
            )

        # 5. 与规则策略实例互斥检查
        instances = await asyncio.to_thread(self.engine.list_instances, env)
        for item in instances:
            if item.get("instrument") == inst and item.get("status") in ACTIVE_STATUSES:
                return await self._save_event_and_log(
                    cfg,
                    sig,
                    event_key,
                    "skipped_strategy_conflict",
                    f"合约 {inst} 已有运行中的规则策略（{item['instance_id']}），跳过跟单避免仓位冲突",
                    instrument=inst,
                    push_telegram=True,
                    level="warning",
                )

        client = self.engine.client_for(env)
        if not client.configured:
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "blocked_not_configured",
                f"服务端尚未配置 {env} 环境的 OKX API 凭据",
                instrument=inst,
                push_telegram=True,
                level="warning",
            )

        spec = await self._ensure_spec(inst)
        margin_mode: MarginModeKind = cfg.margin_mode or sig.margin_mode

        # 5.5 超过指定杠杆上限则跳过开仓/加仓（减仓和平仓始终放行）
        if (
            sig.event in ("open", "add")
            and cfg.skip_leverage_above is not None
            and sig.leverage is not None
            and sig.leverage > cfg.skip_leverage_above
        ):
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "skipped_high_leverage",
                f"源信号杠杆 {sig.leverage}x 超过跳过阈值 {cfg.skip_leverage_above}x，已跳过{ '开仓' if sig.event == 'open' else '加仓' }",
                instrument=inst,
                push_telegram=True,
                level="warning",
            )

        target_lev = self._compute_target_leverage(cfg, sig, spec)

        # 6. 纯杠杆调整事件
        if sig.event == "leverage_update":
            if sig.leverage is None:
                return await self._save_event_and_log(
                    cfg, sig, event_key, "skipped_no_leverage", "更新消息未携带有效杠杆倍数", instrument=inst
                )
            try:
                lev_res = await self.engine.set_leverage(
                    env, inst, _format_leverage(target_lev), margin_mode, source="signal_follow"
                )
            except ValueError as exc:
                return await self._save_event_and_log(
                    cfg, sig, event_key, "blocked_leverage_risk", str(exc), instrument=inst, level="warning"
                )
            except OkxApiError as exc:
                return await self._save_event_and_log(
                    cfg,
                    sig,
                    event_key,
                    "failed_leverage_update",
                    f"OKX 拒绝调整杠杆至 {_format_leverage(target_lev)}x（保留当前杠杆）：{exc}",
                    instrument=inst,
                    push_telegram=True,
                    level="warning",
                )
            pos_record = await asyncio.to_thread(
                self.store.get_record, _KIND_POS, _pos_key(cfg.channel_id, inst, sig.side), scope
            )
            if pos_record is not None:
                pos_record["leverage"] = _format_leverage(target_lev)
                pos_record["updated_at"] = time.time()
                await asyncio.to_thread(
                    self.store.put_record, _KIND_POS, _pos_key(cfg.channel_id, inst, sig.side), pos_record, scope
                )
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "updated",
                f"已同步杠杆为 {margin_mode} {_format_leverage(target_lev)}x",
                instrument=inst,
                order=lev_res,
            )

        try:
            acct_cfg = await client.get_account_config()
            pos_mode = str(acct_cfg.get("posMode") or "net_mode")
            balance = await client.get_balance()
            positions = await client.get_positions(inst)
            ticker = await client.get_ticker(inst)
            live_price = number(ticker.get("last") or ticker.get("markPx"), "最新价", positive=True)
        except Exception as exc:
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "failed_market_data",
                f"拉取 OKX 实时账户或行情失败：{exc}",
                instrument=inst,
                push_telegram=True,
                level="warning",
            )

        # 7. 可选滑点校验（仅开仓/加仓）
        if sig.event in ("open", "add") and cfg.max_slippage_bps is not None:
            ref_px = sig.current_price or sig.entry_price
            if ref_px is not None and ref_px > 0:
                adverse_move = (live_price - ref_px) / ref_px if sig.side == "long" else (ref_px - live_price) / ref_px
                slip_bps = adverse_move * Decimal(10000)
                if slip_bps > cfg.max_slippage_bps:
                    return await self._save_event_and_log(
                        cfg,
                        sig,
                        event_key,
                        "skipped_slippage",
                        f"不利滑点 {slip_bps:.1f} bps 超过上限 {cfg.max_slippage_bps} bps，跳过追单",
                        instrument=inst,
                        level="warning",
                    )

        if sig.event == "open":
            return await self._handle_open(cfg, sig, event_key, inst, margin_mode, target_lev, pos_mode, balance, positions, live_price, spec, policy.require_stop_loss)
        if sig.event == "add":
            return await self._handle_add(cfg, sig, event_key, inst, margin_mode, target_lev, pos_mode, balance, positions, live_price, spec, policy.require_stop_loss)
        if sig.event == "reduce":
            return await self._handle_reduce(cfg, sig, event_key, inst, margin_mode, pos_mode, positions, live_price, spec, policy.require_stop_loss)
        return await self._handle_close(cfg, sig, event_key, inst, margin_mode, positions)

    async def _handle_open(
        self,
        cfg: SignalChannelConfig,
        sig: ParsedTradeSignal,
        event_key: str,
        inst: str,
        margin_mode: MarginModeKind,
        target_lev: Decimal,
        pos_mode: str,
        balance: Mapping[str, object],
        positions: list[dict[str, object]],
        live_price: Decimal,
        spec: Mapping[str, object],
        require_stop_loss: bool,
    ) -> dict[str, object]:
        env = cfg.env
        scope = _exec_scope(env)
        pkey = _pos_key(cfg.channel_id, inst, sig.side)
        tracked = await asyncio.to_thread(self.store.get_record, _KIND_POS, pkey, scope)
        if tracked is not None:
            return await self._save_event_and_log(
                cfg, sig, event_key, "skipped_already_open", f"{inst} {sig.side} 已有活跃跟单仓位，跳过重复开首单", instrument=inst
            )

        # 单向持仓模式下若存在本频道追踪的反向仓位，先平掉再反手开仓
        if pos_mode == "net_mode":
            opp_side: SideKind = "short" if sig.side == "long" else "long"
            opp_key = _pos_key(cfg.channel_id, inst, opp_side)
            opp_tracked = await asyncio.to_thread(self.store.get_record, _KIND_POS, opp_key, scope)
            opp_live = _extract_side_position(positions, inst, margin_mode, opp_side)
            if opp_live is not None:
                if opp_tracked is None:
                    return await self._save_event_and_log(
                        cfg,
                        sig,
                        event_key,
                        "skipped_opposite_unmanaged",
                        f"单向持仓模式下检测到未受管反向仓位 {inst} {opp_side}，拒绝覆盖",
                        instrument=inst,
                        push_telegram=True,
                        level="warning",
                    )
                old_algo = str(opp_tracked.get("protection_algo_id") or "")
                await self._cancel_protection_safely(env, inst, old_algo)
                rev_draft = OrderDraft(
                    instrument=inst,
                    action="close",
                    direction=opp_side,
                    order_type="market",
                    size=str(opp_live[1]),
                    margin=margin_mode,
                    reason=f"跟单反手平仓 [{cfg.channel_id}] #{sig.message_id}",
                    source="signal_follow",
                )
                rev_res = await self.engine.execute_order(
                    env,
                    rev_draft,
                    source="signal_follow",
                    reason=rev_draft.reason,
                    client_id=_deterministic_client_id(cfg.channel_id, sig.idempotency_key, "revclose"),
                )
                if rev_res.get("status") not in ("filled", "live", "partially_filled"):
                    return await self._save_event_and_log(
                        cfg,
                        sig,
                        event_key,
                        "blocked_reverse_close_failed",
                        "反手前平仓未确认成交，取消开新仓",
                        instrument=inst,
                        order=rev_res,
                        push_telegram=True,
                        level="warning",
                    )
                await asyncio.to_thread(self.store.delete_record, _KIND_POS, opp_key, scope)

        try:
            await self.engine.set_leverage(
                env, inst, _format_leverage(target_lev), margin_mode, source="signal_follow"
            )
        except ValueError as exc:
            return await self._save_event_and_log(
                cfg, sig, event_key, "blocked_leverage_risk", str(exc), instrument=inst, push_telegram=True, level="warning"
            )
        except OkxApiError as exc:
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "failed_leverage",
                f"OKX 调整开仓杠杆至 {_format_leverage(target_lev)}x 失败，跳过开仓：{exc}",
                instrument=inst,
                push_telegram=True,
                level="warning",
            )

        equity = _decimal_or_zero(balance.get("totalEq") or balance.get("availEq"))
        avail_eq = _decimal_or_zero(balance.get("availEq") or balance.get("totalEq"))
        if equity <= 0:
            return await self._save_event_and_log(
                cfg, sig, event_key, "skipped_zero_equity", "账户可用权益不足，跳过开仓", instrument=inst, level="warning"
            )

        base_equity = self._effective_base_equity(cfg, equity)
        base_notional = base_equity * (cfg.initial_margin_pct / Decimal(100)) * target_lev
        avail_cap = avail_eq * Decimal("0.95") * target_lev
        target_notional = min(base_notional, avail_cap)
        try:
            contracts = notional_to_contracts(target_notional, live_price, spec)
        except ValueError as exc:
            return await self._save_event_and_log(
                cfg, sig, event_key, "skipped_below_min_size", str(exc), instrument=inst, level="warning"
            )

        sl_price = self._compute_stop_price(
            sig.side, live_price, cfg.stop_loss_pct, spec.get("tickSz", "0.1"), leverage=target_lev
        )
        draft = OrderDraft(
            instrument=inst,
            action="open",
            direction=sig.side,
            order_type="market",
            size=str(contracts),
            margin=margin_mode,
            stop_loss=str(sl_price),
            reason=f"跟单开仓 [{cfg.channel_id}] {sig.account} #{sig.message_id}",
            source="signal_follow",
        )
        res = await self.engine.execute_order(
            env,
            draft,
            source="signal_follow",
            reason=draft.reason,
            client_id=_deterministic_client_id(cfg.channel_id, sig.idempotency_key, "open"),
            leverage=target_lev,
        )
        order_status = str(res.get("status") or "")
        if order_status not in ("filled", "live", "partially_filled"):
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                order_status or "failed",
                str(res.get("reason") or res.get("error") or "开仓未成交"),
                instrument=inst,
                order=res,
                push_telegram=True,
                level="warning",
            )

        fill_px = _decimal_or_zero(res.get("avg_price")) or live_price
        filled_sz = _decimal_or_zero(res.get("filled_size"))
        local_size = filled_sz if filled_sz > 0 else contracts
        algo_id = str(res.get("protection_algo_id") or "")
        if not algo_id and require_stop_loss:
            algo_id = await self._place_protection_stop(env, inst, sig.side, local_size, margin_mode, sl_price, pos_mode)

        now = time.time()
        await asyncio.to_thread(
            self.store.put_record,
            _KIND_POS,
            pkey,
            {
                "channel_id": cfg.channel_id,
                "instrument": inst,
                "side": sig.side,
                "margin_mode": margin_mode,
                "leverage": _format_leverage(target_lev),
                "source_init_qty": str(sig.qty) if sig.qty is not None else "",
                "source_qty": str(sig.qty) if sig.qty is not None else "",
                "source_avg_px": str(sig.entry_price) if sig.entry_price is not None else "",
                "local_size": str(local_size),
                "local_avg_px": str(fill_px),
                "protection_algo_id": algo_id,
                "open_message_id": sig.message_id,
                "opened_at": now,
                "updated_at": now,
            },
            scope,
        )
        notional_text = format_notional_u(contracts_to_notional(local_size, fill_px, spec))
        return await self._save_event_and_log(
            cfg,
            sig,
            event_key,
            order_status,
            f"已跟单开仓 {inst} {sig.side} {_format_leverage(target_lev)}x · 名义约 {notional_text} · 止损 {sl_price}",
            instrument=inst,
            order=res,
        )

    async def _handle_add(
        self,
        cfg: SignalChannelConfig,
        sig: ParsedTradeSignal,
        event_key: str,
        inst: str,
        margin_mode: MarginModeKind,
        target_lev: Decimal,
        pos_mode: str,
        balance: Mapping[str, object],
        positions: list[dict[str, object]],
        live_price: Decimal,
        spec: Mapping[str, object],
        require_stop_loss: bool,
    ) -> dict[str, object]:
        env = cfg.env
        scope = _exec_scope(env)
        pkey = _pos_key(cfg.channel_id, inst, sig.side)
        tracked = await asyncio.to_thread(self.store.get_record, _KIND_POS, pkey, scope)
        if tracked is None:
            if not cfg.enter_on_add_if_flat:
                return await self._save_event_and_log(
                    cfg,
                    sig,
                    event_key,
                    "skipped_no_base_position",
                    f"本地未持有 {inst} {sig.side} 跟单底仓，按配置不半途追加仓单",
                    instrument=inst,
                )
            return await self._handle_open(
                cfg, sig, event_key, inst, margin_mode, target_lev, pos_mode, balance, positions, live_price, spec, require_stop_loss
            )

        live_pos = _extract_side_position(positions, inst, margin_mode, sig.side)
        if live_pos is None:
            old_algo = str(tracked.get("protection_algo_id") or "")
            await self._cancel_protection_safely(env, inst, old_algo)
            await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "skipped_position_closed_externally",
                f"交易所侧 {inst} {sig.side} 持仓已归零，已撤残留保护单并清理本地镜像，跳过加仓",
                instrument=inst,
                level="warning",
            )

        try:
            await self.engine.set_leverage(
                env, inst, _format_leverage(target_lev), margin_mode, source="signal_follow"
            )
        except ValueError as exc:
            return await self._save_event_and_log(
                cfg, sig, event_key, "blocked_leverage_risk", str(exc), instrument=inst, push_telegram=True, level="warning"
            )
        except OkxApiError as exc:
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "failed_leverage",
                f"OKX 调整加仓杠杆至 {_format_leverage(target_lev)}x 失败，跳过加仓：{exc}",
                instrument=inst,
                push_telegram=True,
                level="warning",
            )

        equity = _decimal_or_zero(balance.get("totalEq") or balance.get("availEq"))
        avail_eq = _decimal_or_zero(balance.get("availEq") or balance.get("totalEq"))
        current_local_size = live_pos[0]
        unit = contract_unit(spec)
        current_local_notional = current_local_size * unit * live_price
        base_equity = self._effective_base_equity(cfg, equity)
        max_total_notional = base_equity * (cfg.max_margin_pct / Decimal(100)) * target_lev
        remaining_cap = max(Decimal(0), max_total_notional - current_local_notional)
        avail_cap = avail_eq * Decimal("0.95") * target_lev

        prev_src = sig.prev_qty if (sig.prev_qty is not None and sig.prev_qty > 0) else _decimal_or_zero(tracked.get("source_qty"))
        if prev_src > 0 and sig.qty is not None and sig.qty > prev_src:
            ratio = (sig.qty - prev_src) / prev_src
            desired_add_notional = current_local_notional * ratio
        else:
            desired_add_notional = remaining_cap * Decimal("0.5")

        add_notional = min(desired_add_notional, remaining_cap, avail_cap)
        if add_notional <= 0:
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                "skipped_margin_cap",
                f"已达单币累计保证金上限 {cfg.max_margin_pct}% 或可用保证金不足，跳过加仓",
                instrument=inst,
            )

        try:
            add_contracts = notional_to_contracts(add_notional, live_price, spec)
        except ValueError as exc:
            return await self._save_event_and_log(
                cfg, sig, event_key, "skipped_margin_cap", f"加仓额度不足最小下单量：{exc}", instrument=inst
            )

        sl_price = self._compute_stop_price(
            sig.side, live_price, cfg.stop_loss_pct, spec.get("tickSz", "0.1"), leverage=target_lev
        )
        draft = OrderDraft(
            instrument=inst,
            action="open",
            direction=sig.side,
            order_type="market",
            size=str(add_contracts),
            margin=margin_mode,
            stop_loss=str(sl_price),
            reason=f"跟单加仓 [{cfg.channel_id}] {sig.account} #{sig.message_id}",
            source="signal_follow",
        )
        res = await self.engine.execute_order(
            env,
            draft,
            source="signal_follow",
            reason=draft.reason,
            client_id=_deterministic_client_id(cfg.channel_id, sig.idempotency_key, "add"),
            leverage=target_lev,
        )
        order_status = str(res.get("status") or "")
        if order_status not in ("filled", "live", "partially_filled"):
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                order_status or "failed",
                str(res.get("reason") or res.get("error") or "加仓未成交"),
                instrument=inst,
                order=res,
                push_telegram=True,
                level="warning",
            )

        added_sz = _decimal_or_zero(res.get("filled_size"))
        added_sz = added_sz if added_sz > 0 else add_contracts
        fill_px = _decimal_or_zero(res.get("avg_price")) or live_price
        new_total_size = current_local_size + added_sz
        prev_avg = live_pos[2] if live_pos[2] > 0 else _decimal_or_zero(tracked.get("local_avg_px"))
        new_avg_px = (
            (current_local_size * prev_avg + added_sz * fill_px) / new_total_size
            if prev_avg > 0 and new_total_size > 0
            else fill_px
        )

        # 替换保护单为覆盖新总持仓的统一硬止损
        old_algo = str(tracked.get("protection_algo_id") or "")
        new_attached_algo = str(res.get("protection_algo_id") or "")
        await self._cancel_protection_safely(env, inst, old_algo)
        if new_attached_algo and new_attached_algo != old_algo:
            await self._cancel_protection_safely(env, inst, new_attached_algo)

        unified_sl = self._compute_stop_price(
            sig.side, new_avg_px, cfg.stop_loss_pct, spec.get("tickSz", "0.1"), leverage=target_lev
        )
        unified_algo = ""
        if require_stop_loss:
            unified_algo = await self._place_protection_stop(
                env, inst, sig.side, new_total_size, margin_mode, unified_sl, pos_mode
            )

        tracked["leverage"] = _format_leverage(target_lev)
        if sig.qty is not None:
            tracked["source_qty"] = str(sig.qty)
        if sig.entry_price is not None:
            tracked["source_avg_px"] = str(sig.entry_price)
        tracked["local_size"] = str(new_total_size)
        tracked["local_avg_px"] = str(new_avg_px)
        tracked["protection_algo_id"] = unified_algo
        tracked["updated_at"] = time.time()
        await asyncio.to_thread(self.store.put_record, _KIND_POS, pkey, tracked, scope)

        notional_text = format_notional_u(contracts_to_notional(added_sz, fill_px, spec))
        return await self._save_event_and_log(
            cfg,
            sig,
            event_key,
            order_status,
            f"已跟单加仓 {inst} {sig.side} · 新增约 {notional_text} · 新均价 {new_avg_px:.2f} · 统一止损 {unified_sl}",
            instrument=inst,
            order=res,
        )

    async def _handle_reduce(
        self,
        cfg: SignalChannelConfig,
        sig: ParsedTradeSignal,
        event_key: str,
        inst: str,
        margin_mode: MarginModeKind,
        pos_mode: str,
        positions: list[dict[str, object]],
        live_price: Decimal,
        spec: Mapping[str, object],
        require_stop_loss: bool,
    ) -> dict[str, object]:
        env = cfg.env
        scope = _exec_scope(env)
        pkey = _pos_key(cfg.channel_id, inst, sig.side)
        tracked = await asyncio.to_thread(self.store.get_record, _KIND_POS, pkey, scope)
        live_pos = _extract_side_position(positions, inst, margin_mode, sig.side)
        if tracked is None or live_pos is None:
            if tracked is not None and live_pos is None:
                old_algo = str(tracked.get("protection_algo_id") or "")
                await self._cancel_protection_safely(env, inst, old_algo)
                await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
            return await self._save_event_and_log(
                cfg, sig, event_key, "skipped_no_position", f"当前无 {inst} {sig.side} 跟单持仓可减", instrument=inst
            )

        avail_sz = live_pos[1]
        local_sz = min(_decimal_or_zero(tracked.get("local_size")) or avail_sz, avail_sz)
        prev_src = sig.prev_qty if (sig.prev_qty is not None and sig.prev_qty > 0) else _decimal_or_zero(tracked.get("source_qty"))
        if prev_src > 0 and sig.qty is not None and sig.qty < prev_src:
            ratio = (prev_src - sig.qty) / prev_src
        elif prev_src > 0 and sig.delta_qty is not None and sig.delta_qty > 0:
            ratio = min(Decimal(1), sig.delta_qty / prev_src)
        else:
            ratio = Decimal("0.5")

        min_sz = number(spec["minSz"], "最小张数", positive=True)
        close_sz = _floor_lot(local_sz * ratio, spec["lotSz"])
        if ratio >= Decimal("0.95") or (local_sz - close_sz) < min_sz:
            close_sz = avail_sz
        if close_sz < min_sz:
            close_sz = avail_sz

        old_algo = str(tracked.get("protection_algo_id") or "")
        await self._cancel_protection_safely(env, inst, old_algo)

        draft = OrderDraft(
            instrument=inst,
            action="close",
            direction=sig.side,
            order_type="market",
            size=str(close_sz),
            margin=margin_mode,
            reason=f"跟单减仓 [{cfg.channel_id}] {sig.account} #{sig.message_id}",
            source="signal_follow",
        )
        res = await self.engine.execute_order(
            env,
            draft,
            source="signal_follow",
            reason=draft.reason,
            client_id=_deterministic_client_id(cfg.channel_id, sig.idempotency_key, "reduce"),
        )
        order_status = str(res.get("status") or "")
        if order_status not in ("filled", "live", "partially_filled"):
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                order_status or "failed",
                str(res.get("reason") or res.get("error") or "减仓未成交"),
                instrument=inst,
                order=res,
                push_telegram=True,
                level="warning",
            )

        filled = _decimal_or_zero(res.get("filled_size"))
        closed_actual = filled if filled > 0 else close_sz
        remaining = max(Decimal(0), live_pos[0] - closed_actual)
        if remaining < min_sz:
            await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
            return await self._save_event_and_log(
                cfg, sig, event_key, order_status, f"已跟单减仓至清仓：{inst} {sig.side}", instrument=inst, order=res
            )

        avg_px = live_pos[2] if live_pos[2] > 0 else (_decimal_or_zero(tracked.get("local_avg_px")) or live_price)
        tracked_lev = _decimal_or_zero(tracked.get("leverage")) or None
        new_sl = self._compute_stop_price(
            sig.side, avg_px, cfg.stop_loss_pct, spec.get("tickSz", "0.1"), leverage=tracked_lev
        )
        new_algo = ""
        if require_stop_loss:
            new_algo = await self._place_protection_stop(env, inst, sig.side, remaining, margin_mode, new_sl, pos_mode)

        if sig.qty is not None:
            tracked["source_qty"] = str(sig.qty)
        tracked["local_size"] = str(remaining)
        tracked["protection_algo_id"] = new_algo
        tracked["updated_at"] = time.time()
        await asyncio.to_thread(self.store.put_record, _KIND_POS, pkey, tracked, scope)
        return await self._save_event_and_log(
            cfg,
            sig,
            event_key,
            order_status,
            f"已跟单减仓 {inst} {sig.side} · 剩余 {remaining} 张 · 止损 {new_sl}",
            instrument=inst,
            order=res,
        )

    async def _handle_close(
        self,
        cfg: SignalChannelConfig,
        sig: ParsedTradeSignal,
        event_key: str,
        inst: str,
        margin_mode: MarginModeKind,
        positions: list[dict[str, object]],
    ) -> dict[str, object]:
        env = cfg.env
        scope = _exec_scope(env)
        pkey = _pos_key(cfg.channel_id, inst, sig.side)
        tracked = await asyncio.to_thread(self.store.get_record, _KIND_POS, pkey, scope)
        live_pos = _extract_side_position(positions, inst, margin_mode, sig.side)
        if tracked is None or live_pos is None:
            if tracked is not None and live_pos is None:
                old_algo = str(tracked.get("protection_algo_id") or "")
                await self._cancel_protection_safely(env, inst, old_algo)
                await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
            return await self._save_event_and_log(
                cfg, sig, event_key, "skipped_no_position", f"当前无 {inst} {sig.side} 跟单持仓可平", instrument=inst
            )

        old_algo = str(tracked.get("protection_algo_id") or "")
        await self._cancel_protection_safely(env, inst, old_algo)

        spec = await self._ensure_spec(inst)
        min_sz = number(spec["minSz"], "最小张数", positive=True)
        avail_sz = live_pos[1]
        tracked_sz = _decimal_or_zero(tracked.get("local_size")) or avail_sz
        close_sz = min(tracked_sz, avail_sz)
        if avail_sz - close_sz < min_sz:
            close_sz = avail_sz
        close_sz = _floor_lot(close_sz, spec["lotSz"])
        if close_sz < min_sz:
            close_sz = avail_sz

        draft = OrderDraft(
            instrument=inst,
            action="close",
            direction=sig.side,
            order_type="market",
            size=str(close_sz),
            margin=margin_mode,
            reason=f"跟单全平 [{cfg.channel_id}] {sig.account} #{sig.message_id}",
            source="signal_follow",
        )
        res = await self.engine.execute_order(
            env,
            draft,
            source="signal_follow",
            reason=draft.reason,
            client_id=_deterministic_client_id(cfg.channel_id, sig.idempotency_key, "close"),
        )
        order_status = str(res.get("status") or "")
        if order_status not in ("filled", "live", "partially_filled"):
            return await self._save_event_and_log(
                cfg,
                sig,
                event_key,
                order_status or "failed",
                str(res.get("reason") or res.get("error") or "平仓未成交"),
                instrument=inst,
                order=res,
                push_telegram=True,
                level="warning",
            )

        await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
        partial_note = f"（仅平本频道追踪 {close_sz} 张，保留同方向其余仓位）" if close_sz < avail_sz else ""
        return await self._save_event_and_log(
            cfg, sig, event_key, order_status, f"已跟单全平 {inst} {sig.side}{partial_note}", instrument=inst, order=res
        )

    async def list_live_exchange_positions(self, env: Environment) -> dict[str, object]:
        """拉取交易所当前活跃永续持仓，并标注当前归属（未跟随 / TG跟单频道 / 云端策略实例）。"""
        client = self.engine.client_for(env)
        if not client.configured:
            raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")

        positions = await client.get_positions()
        scope = _exec_scope(env)
        tracked_rows = await asyncio.to_thread(self.store.list_records, _KIND_POS, scope, 200)
        channels_all = await asyncio.to_thread(self._load_all_configs)
        env_channels = [cfg for cfg in channels_all if cfg.env == env]
        channel_names = {cfg.channel_id: cfg.name for cfg in env_channels}

        signal_owner: dict[tuple[str, SideKind], str] = {}
        for _pkey, raw_pos in tracked_rows:
            inst_raw = str(raw_pos.get("instrument") or "").strip().upper()
            side_raw = str(raw_pos.get("side") or "")
            cid = str(raw_pos.get("channel_id") or "")
            if inst_raw and side_raw in ("long", "short") and cid:
                side_val: SideKind = "long" if side_raw == "long" else "short"
                signal_owner[(inst_raw, side_val)] = cid

        env_instances = await asyncio.to_thread(self.engine.list_instances, env)
        strategy_owner: dict[tuple[str, SideKind], tuple[str, str]] = {}
        for inst_row in env_instances:
            pos_raw = inst_row.get("position")
            if not isinstance(pos_raw, Mapping):
                continue
            p_inst = str(pos_raw.get("instrument") or inst_row.get("instrument") or "").strip().upper()
            p_side = str(pos_raw.get("direction") or "")
            iid = str(inst_row.get("instance_id") or "")
            iname = str(inst_row.get("name") or iid)
            if p_inst and p_side in ("long", "short") and iid:
                side_val2: SideKind = "long" if p_side == "long" else "short"
                strategy_owner[(p_inst, side_val2)] = (iid, iname)

        items: list[dict[str, object]] = []
        for pos in positions:
            inst = str(pos.get("instId") or "").strip().upper()
            inst_type = str(pos.get("instType") or "").strip().upper()
            if not inst or (inst_type and inst_type != "SWAP" and not inst.endswith("-SWAP")):
                continue
            if not inst_type and not inst.endswith("-SWAP"):
                continue
            raw_sz = _decimal_or_zero(pos.get("pos"))
            if raw_sz == 0:
                continue
            pos_side = str(pos.get("posSide") or "net").strip().lower()
            if pos_side == "net":
                side: SideKind = "long" if raw_sz > 0 else "short"
            elif pos_side in ("long", "short"):
                side = "long" if pos_side == "long" else "short"
            else:
                continue
            total_sz = abs(raw_sz)
            avg_px = _decimal_or_zero(pos.get("avgPx") or pos.get("markPx") or "0")
            margin_mode: MarginModeKind = (
                "isolated" if str(pos.get("mgnMode") or "").strip().lower() == "isolated" else "cross"
            )
            lev_val = _decimal_or_zero(pos.get("lever"))
            lev_str = _format_leverage(lev_val) if lev_val > 0 else "—"

            binding_kind: Literal["none", "signal", "strategy"] = "none"
            binding_id = ""
            binding_label = "未跟随（手动）"
            if (inst, side) in signal_owner:
                cid = signal_owner[(inst, side)]
                binding_kind = "signal"
                binding_id = cid
                binding_label = f"TG跟单 · {channel_names.get(cid, cid)}"
            elif (inst, side) in strategy_owner:
                iid, iname = strategy_owner[(inst, side)]
                binding_kind = "strategy"
                binding_id = iid
                binding_label = f"策略 · {iname}"

            items.append({
                "instrument": inst,
                "side": side,
                "margin_mode": margin_mode,
                "leverage": lev_str,
                "size": str(total_sz),
                "notional_usd": str(pos.get("notionalUsd") or ""),
                "avg_px": str(avg_px) if avg_px > 0 else "0",
                "mark_px": str(pos.get("markPx") or pos.get("last") or ""),
                "upl": str(pos.get("upl") or ""),
                "binding_kind": binding_kind,
                "binding_id": binding_id,
                "binding_label": binding_label,
            })

        return {
            "env": env,
            "items": items,
            "channels": [
                {"channel_id": cfg.channel_id, "name": cfg.name, "enabled": cfg.enabled}
                for cfg in env_channels
            ],
            "strategies": [
                {
                    "instance_id": str(row.get("instance_id") or ""),
                    "name": str(row.get("name") or row.get("instance_id") or ""),
                    "instrument": str(row.get("instrument") or ""),
                    "bar": str(row.get("bar") or ""),
                    "status": str(row.get("status") or ""),
                }
                for row in env_instances
            ],
        }

    async def apply_position_bindings(
        self,
        env: Environment,
        bindings: list[Mapping[str, object]],
    ) -> dict[str, object]:
        """按用户逐条选择的归属关系，将交易所持仓绑定到 TG 跟单频道、云端策略或解除跟随。"""
        client = self.engine.client_for(env)
        if not client.configured:
            raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")

        positions = await client.get_positions()
        live_map: dict[tuple[str, SideKind], dict[str, object]] = {}
        for pos in positions:
            inst = str(pos.get("instId") or "").strip().upper()
            inst_type = str(pos.get("instType") or "").strip().upper()
            if not inst or (inst_type and inst_type != "SWAP" and not inst.endswith("-SWAP")):
                continue
            if not inst_type and not inst.endswith("-SWAP"):
                continue
            raw_sz = _decimal_or_zero(pos.get("pos"))
            if raw_sz == 0:
                continue
            pos_side = str(pos.get("posSide") or "net").strip().lower()
            if pos_side == "net":
                side: SideKind = "long" if raw_sz > 0 else "short"
            elif pos_side in ("long", "short"):
                side = "long" if pos_side == "long" else "short"
            else:
                continue
            live_map[(inst, side)] = pos

        channels_all = await asyncio.to_thread(self._load_all_configs)
        env_channels = {cfg.channel_id: cfg for cfg in channels_all if cfg.env == env}
        scope = _exec_scope(env)
        now = time.time()

        bound_signal = 0
        bound_strategy = 0
        unbound = 0
        skipped = 0

        for item in bindings:
            inst = instrument_id(str(item.get("instrument") or ""))
            side_raw = str(item.get("side") or "").strip().lower()
            if side_raw not in ("long", "short"):
                raise ValueError(f"无效的持仓方向：{side_raw}")
            side_val: SideKind = "long" if side_raw == "long" else "short"
            target_kind = str(item.get("target_kind") or "none").strip().lower()
            if target_kind not in ("none", "signal", "strategy"):
                raise ValueError(f"不支持的跟随类型：{target_kind}")
            target_id = str(item.get("target_id") or "").strip()

            live = live_map.get((inst, side_val))
            if live is None:
                skipped += 1
                continue

            total_sz = abs(_decimal_or_zero(live.get("pos")))
            avg_px = _decimal_or_zero(live.get("avgPx") or live.get("markPx") or "0")
            margin_mode: MarginModeKind = (
                "isolated" if str(live.get("mgnMode") or "").strip().lower() == "isolated" else "cross"
            )
            lev_val = _decimal_or_zero(live.get("lever"))

            # 先校验目标合法性，避免中途解绑后报错
            target_cfg: SignalChannelConfig | None = None
            if target_kind == "signal":
                clean_cid = target_id.lower()
                target_cfg = env_channels.get(clean_cid)
                if target_cfg is None:
                    raise ValueError(f"未找到绑定到 {env} 环境的信号频道：{target_id}")
            elif target_kind == "strategy":
                inst_row = await asyncio.to_thread(self.engine.get_instance, env, target_id)
                if inst_row is None:
                    raise ValueError(f"未找到云端策略实例：{target_id}")
                if str(inst_row.get("instrument") or "").upper() != inst:
                    raise ValueError(f"策略 {inst_row.get('name') or target_id} 监控合约与 {inst} 不匹配")

            # 清理该 (inst, side) 在其他频道或策略上的旧归属（不平仓）
            had_old = False
            tracked_rows = await asyncio.to_thread(self.store.list_records, _KIND_POS, scope, 200)
            for pkey, raw_pos in tracked_rows:
                if (
                    str(raw_pos.get("instrument") or "").strip().upper() == inst
                    and str(raw_pos.get("side") or "") == side_val
                ):
                    old_cid = str(raw_pos.get("channel_id") or "")
                    if target_kind != "signal" or (target_cfg is not None and old_cid != target_cfg.channel_id):
                        await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
                        had_old = True

            env_instances = await asyncio.to_thread(self.engine.list_instances, env)
            for inst_row in env_instances:
                pos_raw = inst_row.get("position")
                if not isinstance(pos_raw, Mapping):
                    continue
                p_inst = str(pos_raw.get("instrument") or inst_row.get("instrument") or "").strip().upper()
                p_side = str(pos_raw.get("direction") or "")
                iid = str(inst_row.get("instance_id") or "")
                if p_inst == inst and p_side == side_val:
                    if target_kind != "strategy" or iid != target_id:
                        if await self.engine.clear_instance_position(env, iid):
                            had_old = True

            if target_kind == "none":
                if had_old:
                    unbound += 1
            elif target_kind == "signal" and target_cfg is not None:
                lev_str = _format_leverage(lev_val) if lev_val > 0 else _format_leverage(target_cfg.fallback_leverage)
                pkey = _pos_key(target_cfg.channel_id, inst, side_val)
                existing = await asyncio.to_thread(self.store.get_record, _KIND_POS, pkey, scope)
                record: dict[str, object] = dict(existing) if existing is not None else {
                    "channel_id": target_cfg.channel_id,
                    "instrument": inst,
                    "side": side_val,
                    "source_init_qty": "",
                    "source_qty": "",
                    "source_avg_px": "",
                    "protection_algo_id": "",
                    "open_message_id": 0,
                    "opened_at": now,
                }
                record["margin_mode"] = margin_mode
                record["leverage"] = lev_str
                record["local_size"] = str(total_sz)
                if avg_px > 0:
                    record["local_avg_px"] = str(avg_px)
                elif not record.get("local_avg_px"):
                    record["local_avg_px"] = "0"
                record["sync_source"] = "manual_sync"
                record["updated_at"] = now
                await asyncio.to_thread(self.store.put_record, _KIND_POS, pkey, record, scope)
                bound_signal += 1
                await self._record_log(
                    channel_id=target_cfg.channel_id,
                    env=env,
                    status="synced_manual_position",
                    reason=f"已绑定手动持仓 {inst} {side_val} {lev_str}x · {total_sz} 张 @ {avg_px if avg_px > 0 else '—'}",
                    instrument=inst,
                )
            elif target_kind == "strategy":
                if avg_px <= 0:
                    raise ValueError(f"{inst} {side_val} 缺少有效均价，无法绑定到云端策略")
                await self.engine.adopt_position(
                    env,
                    target_id,
                    instrument=inst,
                    side=side_val,
                    size=total_sz,
                    entry_price=avg_px,
                )
                bound_strategy += 1

        return {
            "env": env,
            "bound_signal": bound_signal,
            "bound_strategy": bound_strategy,
            "unbound": unbound,
            "skipped": skipped,
            "items": await asyncio.to_thread(self.list_positions, env),
        }

    async def sync_exchange_positions(
        self,
        env: Environment,
        *,
        channel_id: str | None = None,
    ) -> dict[str, object]:
        """将交易所当前活跃永续持仓同步/纳管到指定跟单频道的追踪持仓中。"""
        client = self.engine.client_for(env)
        if not client.configured:
            raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")

        configs = await asyncio.to_thread(self._load_all_configs)
        env_configs = [cfg for cfg in configs if cfg.env == env]
        target_cfg: SignalChannelConfig | None = None
        if channel_id and channel_id.strip():
            clean_cid = channel_id.strip().lower()
            target_cfg = next((cfg for cfg in env_configs if cfg.channel_id == clean_cid), None)
            if target_cfg is None:
                raise ValueError(f"未找到绑定到 {env} 环境的信号频道：{channel_id}")
        else:
            enabled_configs = [cfg for cfg in env_configs if cfg.enabled]
            if len(enabled_configs) == 1:
                target_cfg = enabled_configs[0]
            elif len(env_configs) == 1:
                target_cfg = env_configs[0]
            elif len(enabled_configs) > 1 or len(env_configs) > 1:
                raise ValueError("当前环境存在多个信号频道，请先在上方列表中选中目标频道后再同步")
            else:
                raise ValueError(f"当前 {env} 环境尚未配置 TG 信号跟单频道")

        async with self._lock_for(target_cfg.channel_id):
            scope = _exec_scope(env)
            positions = await client.get_positions()
            tracked_rows = await asyncio.to_thread(self.store.list_records, _KIND_POS, scope, 200)
            tracked_by_pair: dict[tuple[str, SideKind], tuple[str, dict[str, object]]] = {}
            for pkey, raw_pos in tracked_rows:
                inst_raw = str(raw_pos.get("instrument") or "").strip().upper()
                side_raw = str(raw_pos.get("side") or "")
                if inst_raw and side_raw in ("long", "short"):
                    side_val: SideKind = "long" if side_raw == "long" else "short"
                    tracked_by_pair[(inst_raw, side_val)] = (pkey, dict(raw_pos))

            now = time.time()
            live_pairs: set[tuple[str, SideKind]] = set()
            adopted = 0
            updated = 0
            cleared = 0
            skipped_other = 0

            for pos in positions:
                inst = str(pos.get("instId") or "").strip().upper()
                inst_type = str(pos.get("instType") or "").strip().upper()
                if not inst or (inst_type and inst_type != "SWAP" and not inst.endswith("-SWAP")):
                    continue
                if not inst_type and not inst.endswith("-SWAP"):
                    continue
                raw_sz = _decimal_or_zero(pos.get("pos"))
                if raw_sz == 0:
                    continue
                pos_side = str(pos.get("posSide") or "net").strip().lower()
                if pos_side == "net":
                    side: SideKind = "long" if raw_sz > 0 else "short"
                elif pos_side in ("long", "short"):
                    side = "long" if pos_side == "long" else "short"
                else:
                    continue

                live_pairs.add((inst, side))
                total_sz = abs(raw_sz)
                avg_px = _decimal_or_zero(pos.get("avgPx") or pos.get("markPx") or "0")
                margin_mode: MarginModeKind = (
                    "isolated" if str(pos.get("mgnMode") or "").strip().lower() == "isolated" else "cross"
                )
                lev_val = _decimal_or_zero(pos.get("lever"))
                lev_str = _format_leverage(lev_val) if lev_val > 0 else _format_leverage(target_cfg.fallback_leverage)

                existing_entry = tracked_by_pair.get((inst, side))
                if existing_entry is not None:
                    existing_key, existing_pos = existing_entry
                    existing_cid = str(existing_pos.get("channel_id") or "")
                    if existing_cid != target_cfg.channel_id:
                        skipped_other += 1
                        continue
                    new_pos = dict(existing_pos)
                    changed = (
                        str(existing_pos.get("local_size") or "") != str(total_sz)
                        or (avg_px > 0 and str(existing_pos.get("local_avg_px") or "") != str(avg_px))
                        or str(existing_pos.get("leverage") or "") != lev_str
                        or str(existing_pos.get("margin_mode") or "") != margin_mode
                    )
                    if changed:
                        new_pos["local_size"] = str(total_sz)
                        if avg_px > 0:
                            new_pos["local_avg_px"] = str(avg_px)
                        new_pos["leverage"] = lev_str
                        new_pos["margin_mode"] = margin_mode
                        new_pos["updated_at"] = now
                        await asyncio.to_thread(self.store.put_record, _KIND_POS, existing_key, new_pos, scope)
                        updated += 1
                    continue

                pkey = _pos_key(target_cfg.channel_id, inst, side)
                record: dict[str, object] = {
                    "channel_id": target_cfg.channel_id,
                    "instrument": inst,
                    "side": side,
                    "margin_mode": margin_mode,
                    "leverage": lev_str,
                    "source_init_qty": "",
                    "source_qty": "",
                    "source_avg_px": "",
                    "local_size": str(total_sz),
                    "local_avg_px": str(avg_px) if avg_px > 0 else "0",
                    "protection_algo_id": "",
                    "open_message_id": 0,
                    "sync_source": "manual_sync",
                    "opened_at": now,
                    "updated_at": now,
                }
                await asyncio.to_thread(self.store.put_record, _KIND_POS, pkey, record, scope)
                adopted += 1
                await self._record_log(
                    channel_id=target_cfg.channel_id,
                    env=env,
                    status="synced_manual_position",
                    reason=f"已同步手动持仓 {inst} {side} {lev_str}x · {total_sz} 张 @ {avg_px if avg_px > 0 else '—'}",
                    instrument=inst,
                )

            for pkey, raw_pos in tracked_rows:
                if str(raw_pos.get("channel_id") or "") != target_cfg.channel_id:
                    continue
                inst_raw = str(raw_pos.get("instrument") or "").strip().upper()
                side_raw = str(raw_pos.get("side") or "")
                if not inst_raw or side_raw not in ("long", "short"):
                    continue
                side_val2: SideKind = "long" if side_raw == "long" else "short"
                if (inst_raw, side_val2) not in live_pairs:
                    old_algo = str(raw_pos.get("protection_algo_id") or "")
                    await self._cancel_protection_safely(env, inst_raw, old_algo)
                    await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
                    cleared += 1

            items = await asyncio.to_thread(self.list_positions, env)
            return {
                "env": env,
                "channel_id": target_cfg.channel_id,
                "adopted": adopted,
                "updated": updated,
                "cleared": cleared,
                "skipped_other": skipped_other,
                "items": items,
            }

    async def close_tracked_position(
        self,
        env: Environment,
        channel_id: str,
        inst_id: str,
        side: SideKind,
        *,
        reason: str = "手动平掉跟单仓位",
    ) -> dict[str, object]:
        """主动平掉单个频道追踪的跟单仓位（隔离张数，不误伤手动仓位）。"""
        clean_cid = channel_id.strip().lower()
        inst = instrument_id(inst_id)
        async with self._lock_for(clean_cid):
            return await self._close_tracked_position_unlocked(env, clean_cid, inst, side, reason=reason)

    async def _close_tracked_position_unlocked(
        self,
        env: Environment,
        clean_cid: str,
        inst: str,
        side: SideKind,
        *,
        reason: str,
    ) -> dict[str, object]:
        scope = _exec_scope(env)
        pkey = _pos_key(clean_cid, inst, side)
        tracked = await asyncio.to_thread(self.store.get_record, _KIND_POS, pkey, scope)
        if tracked is None:
            raise ValueError(f"未找到跟单追踪持仓：{clean_cid} {inst} {side}")
        old_algo = str(tracked.get("protection_algo_id") or "")
        margin_mode: MarginModeKind = "isolated" if tracked.get("margin_mode") == "isolated" else "cross"
        client = self.engine.client_for(env)
        if not client.configured:
            raise ValueError(f"服务端尚未配置 {env} 环境的 OKX API 凭据")
        positions = await client.get_positions(inst)
        live_pos = _extract_side_position(positions, inst, margin_mode, side)
        await self._cancel_protection_safely(env, inst, old_algo)
        if live_pos is None:
            await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
            await self._record_log(
                channel_id=clean_cid,
                env=env,
                status="cleared_empty",
                reason=f"{inst} {side} 交易所已空仓，已撤销残留保护单并清理追踪镜像",
                instrument=inst,
            )
            return {"status": "cleared_empty", "instrument": inst, "side": side, "channel_id": clean_cid}

        spec = await self._ensure_spec(inst)
        min_sz = number(spec["minSz"], "最小张数", positive=True)
        avail_sz = live_pos[1]
        tracked_sz = _decimal_or_zero(tracked.get("local_size")) or avail_sz
        close_sz = min(tracked_sz, avail_sz)
        if avail_sz - close_sz < min_sz:
            close_sz = avail_sz
        close_sz = _floor_lot(close_sz, spec["lotSz"])
        if close_sz < min_sz:
            close_sz = avail_sz

        draft = OrderDraft(
            instrument=inst,
            action="close",
            direction=side,
            order_type="market",
            size=str(close_sz),
            margin=margin_mode,
            reason=reason,
            source="signal_follow",
        )
        cid_key = f"{time.time_ns()}"
        res = await self.engine.execute_order(
            env,
            draft,
            source="signal_follow",
            reason=reason,
            client_id=_deterministic_client_id(clean_cid, cid_key, "mclose"),
        )
        order_status = str(res.get("status") or "")
        if order_status not in ("filled", "live", "partially_filled"):
            return {"status": order_status or "failed", "reason": str(res.get("reason") or res.get("error") or "平仓失败"), "order": res}
        await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
        await self._record_log(
            channel_id=clean_cid,
            env=env,
            status="closed_tracked",
            reason=f"{reason}：{inst} {side} 平仓 {close_sz} 张",
            instrument=inst,
            order=res,
            push_telegram=True,
        )
        return {"status": order_status, "instrument": inst, "side": side, "channel_id": clean_cid, "closed_size": str(close_sz), "order": res}

    async def reconcile_positions(self, env: Environment) -> dict[str, object]:
        """对账指定环境的所有跟单追踪仓位，及时同步手动全平/减仓并清理残留止损单。"""
        scope = _exec_scope(env)
        tracked_rows = await asyncio.to_thread(self.store.list_records, _KIND_POS, scope, 200)
        if not tracked_rows:
            return {"env": env, "checked": 0, "cleared": 0, "adjusted": 0, "details": []}
        client = self.engine.client_for(env)
        if not client.configured:
            return {"env": env, "checked": 0, "cleared": 0, "adjusted": 0, "details": []}

        acct_cfg = await client.get_account_config()
        pos_mode = str(acct_cfg.get("posMode") or "net_mode")
        positions = await client.get_positions()
        policy = await asyncio.to_thread(self.engine.get_risk_policy, env)
        cleared = 0
        adjusted = 0
        details: list[str] = []

        for pkey, raw_pos in tracked_rows:
            channel_id = str(raw_pos.get("channel_id") or "")
            inst = str(raw_pos.get("instrument") or "")
            side_raw = str(raw_pos.get("side") or "")
            if not channel_id or not inst or side_raw not in ("long", "short"):
                continue
            side: SideKind = "long" if side_raw == "long" else "short"
            margin_mode: MarginModeKind = "isolated" if raw_pos.get("margin_mode") == "isolated" else "cross"
            live_pos = _extract_side_position(positions, inst, margin_mode, side)
            old_algo = str(raw_pos.get("protection_algo_id") or "")
            tracked_sz = _decimal_or_zero(raw_pos.get("local_size"))

            if live_pos is None:
                await self._cancel_protection_safely(env, inst, old_algo)
                await asyncio.to_thread(self.store.delete_record, _KIND_POS, pkey, scope)
                cleared += 1
                msg = f"对账发现 {channel_id} {inst} {side} 已在外部归零，已撤残留保护单并注销追踪镜像"
                details.append(msg)
                await self._record_log(
                    channel_id=channel_id,
                    env=env,
                    status="reconcile_external_close",
                    reason=msg,
                    instrument=inst,
                    push_telegram=True,
                    level="warning",
                )
            elif tracked_sz > 0 and live_pos[0] < tracked_sz:
                new_sz = live_pos[0]
                cfg = await asyncio.to_thread(self.get_channel_config, channel_id)
                sl_pct = cfg.stop_loss_pct if cfg is not None else Decimal("5.0")
                lev_val = _decimal_or_zero(raw_pos.get("leverage")) or None
                avg_px = live_pos[2] if live_pos[2] > 0 else _decimal_or_zero(raw_pos.get("local_avg_px"))
                spec = await self._ensure_spec(inst)
                await self._cancel_protection_safely(env, inst, old_algo)
                new_algo = ""
                if policy.require_stop_loss and avg_px > 0:
                    new_sl = self._compute_stop_price(
                        side, avg_px, sl_pct, spec.get("tickSz", "0.1"), leverage=lev_val
                    )
                    new_algo = await self._place_protection_stop(
                        env, inst, side, new_sz, margin_mode, new_sl, pos_mode
                    )
                updated_pos = dict(raw_pos)
                updated_pos["local_size"] = str(new_sz)
                updated_pos["protection_algo_id"] = new_algo
                updated_pos["updated_at"] = time.time()
                await asyncio.to_thread(self.store.put_record, _KIND_POS, pkey, updated_pos, scope)
                adjusted += 1
                msg = f"对账发现 {channel_id} {inst} {side} 仓位缩减（{tracked_sz} → {new_sz} 张），已同步追踪张数与止损单"
                details.append(msg)
                await self._record_log(
                    channel_id=channel_id,
                    env=env,
                    status="reconcile_partial_reduce",
                    reason=msg,
                    instrument=inst,
                    push_telegram=True,
                    level="info",
                )

        return {"env": env, "checked": len(tracked_rows), "cleared": cleared, "adjusted": adjusted, "details": details}

    async def _reconcile_snapshot(
        self,
        cfg: SignalChannelConfig,
        snap: ParsedPositionSnapshot,
        instruments_map: Mapping[str, Mapping[str, object]],
    ) -> list[dict[str, object]]:
        """利用完整持仓快照兜底检测文案变化导致的漏平仓。"""
        if not snap.is_complete_panel:
            return []
        if cfg.account_filters and snap.account not in cfg.account_filters:
            return []
        snap_keys: set[tuple[str, SideKind]] = set()
        for sp in snap.positions:
            inst = resolve_okx_instrument(sp.raw_symbol, instruments_map)
            if inst is not None:
                snap_keys.add((inst, sp.side))

        scope = _exec_scope(cfg.env)
        tracked_rows = await asyncio.to_thread(self.store.list_records, _KIND_POS, scope, 200)
        outcomes: list[dict[str, object]] = []
        for _pkey, raw_pos in tracked_rows:
            if str(raw_pos.get("channel_id") or "") != cfg.channel_id:
                continue
            inst = str(raw_pos.get("instrument") or "")
            side_raw = str(raw_pos.get("side") or "")
            if not inst or side_raw not in ("long", "short"):
                continue
            side: SideKind = "long" if side_raw == "long" else "short"
            open_mid = int(str(raw_pos.get("open_message_id") or 0))
            if open_mid > 0 and snap.message_id <= open_mid:
                continue
            if (inst, side) in snap_keys:
                continue
            if cfg.snapshot_close_fallback:
                res = await self._close_tracked_position_unlocked(
                    cfg.env,
                    cfg.channel_id,
                    inst,
                    side,
                    reason=f"持仓快照 #{snap.message_id} 确认对方已平仓，兜底自动平仓",
                )
                outcomes.append({"status": "snapshot_fallback_close", "instrument": inst, "side": side, "result": res})
            else:
                msg = f"持仓快照 #{snap.message_id} 中已无 {inst} {side}，但当前未开启快照自动平仓，请尽快核查"
                await self._record_log(
                    channel_id=cfg.channel_id,
                    env=cfg.env,
                    status="snapshot_missing_position",
                    reason=msg,
                    instrument=inst,
                    push_telegram=True,
                    level="warning",
                )
                outcomes.append({"status": "snapshot_missing_position", "instrument": inst, "side": side})
        return outcomes


def _serialize_snapshot(snap: ParsedPositionSnapshot) -> dict[str, object]:
    return {
        "channel": snap.channel,
        "message_id": snap.message_id,
        "sent_at": snap.sent_at,
        "account": snap.account,
        "is_complete_panel": snap.is_complete_panel,
        "content_hash": snap.content_hash,
        "positions": [
            {
                "raw_symbol": p.raw_symbol,
                "side": p.side,
                "qty": str(p.qty) if p.qty is not None else None,
                "entry_price": str(p.entry_price) if p.entry_price is not None else None,
                "current_price": str(p.current_price) if p.current_price is not None else None,
                "leverage": str(p.leverage) if p.leverage is not None else None,
            }
            for p in snap.positions
        ],
    }
