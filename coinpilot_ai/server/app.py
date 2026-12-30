"""CoinPilot AI 服务端 FastAPI 应用入口。

提供 TimescaleDB 历史行情与资金费率查询、动态采集币种管理、云端策略库、
单币波段回测、期现资金费率套利回测及多币种组合回测 API。
"""
import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from decimal import Decimal
import hmac
import logging
import time
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from websockets.asyncio.client import connect as ws_connect

from coinpilot_ai.core.version import VERSION
from coinpilot_ai.market.buffer import CandleRow, candle
from coinpilot_ai.market.intervals import BARS, contiguous, shift
from coinpilot_ai.research.backtest import run_backtest, validate_strategy
from coinpilot_ai.research.evaluator import Environment
from coinpilot_ai.research.funding_arb import run_funding_arb_backtest
from coinpilot_ai.research.portfolio import run_portfolio_backtest
from coinpilot_ai.research.strategy_presets import BUILTIN_STRATEGIES, preset_by_id, preset_strategy
from coinpilot_ai.trading.models import OrderDraft, instrument_id
from coinpilot_ai.trading.risk_policy import ExecutionSource
from .config import ServerConfig
from .db import StorageProtocol, TimescaleStore, json_safe
from .execution import ExecutionEngine
from .indicators import delete_cloud_indicator, list_cloud_indicators, load_cloud_catalog, save_cloud_indicator
from .notify import AlertNotifier
from .okx_private import OkxPrivateProtocol
from .okx_public import OkxPublicClient, PUBLIC_RELAY_PATHS
from .runtime_config import RuntimeConfigStore
from .signal_follower import HtmlFetcher, SignalFollowerManager
from .syncer import MarketSyncer
from .telegram_bot import TelegramBotController
from .updates import AssetIconRelay, UpdateRelay, UpdateRelayError

logger = logging.getLogger(__name__)
_bearer = HTTPBearer(auto_error=False)


class SymbolRequest(BaseModel):
    instrument: str = Field(..., description="OKX USDT 永续合约，例如 XRP-USDT-SWAP 或 XRPUSDT")


class OkxCredentialsUpdateRequest(BaseModel):
    api_key: str | None = None
    secret_key: str | None = None
    passphrase: str | None = None
    clear: bool = False


class TelegramConfigUpdateRequest(BaseModel):
    enabled: bool | None = None
    bot_token: str | None = None
    chat_id: str | None = None
    clear: bool = False


class ServerFeaturesUpdateRequest(BaseModel):
    sync_enabled: bool | None = None
    derivatives_enabled: bool | None = None
    spot_enabled: bool | None = None
    orderbook_enabled: bool | None = None
    execution_enabled: bool | None = None
    sync_interval_seconds: int | None = None
    orderbook_interval_seconds: int | None = None
    execution_poll_seconds: int | None = None
    signal_follow_enabled: bool | None = None
    signal_poll_seconds: int | None = None


class SignalChannelUpsertRequest(BaseModel):
    channel_id: str | None = None
    channel: str = Field(..., min_length=3, max_length=120, description="Telegram 公开频道 URL 或用户名")
    name: str | None = Field(default=None, max_length=120)
    enabled: bool = True
    env: Environment = "demo"
    parser: Literal["auto", "aoying", "liuyuan"] = "auto"
    account_filters: list[str] = Field(default_factory=list)
    allowed_symbols: list[str] = Field(default_factory=lambda: ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])
    ignore_forwarded: bool = True
    poll_interval_seconds: int = Field(default=10, ge=5, le=300)
    initial_margin_pct: str = "50"
    max_margin_pct: str = "90"
    sizing_mode: Literal["account_equity", "fixed_budget"] = "account_equity"
    budget_usdt: str | None = None
    follow_leverage: bool = True
    fallback_leverage: str = "10"
    max_leverage_cap: str | None = None
    skip_leverage_above: str | None = None
    stop_loss_pct: str = "5.0"
    max_signal_age_seconds: int = Field(default=300, ge=10, le=86400)
    max_slippage_bps: str | None = None
    enter_on_add_if_flat: bool = False
    snapshot_close_fallback: bool = True
    margin_mode: Literal["cross", "isolated"] | None = None


class SignalChannelPatchRequest(BaseModel):
    patch: dict[str, object]


class SignalPositionCloseRequest(BaseModel):
    channel_id: str = Field(..., min_length=2, max_length=64)
    instrument: str = Field(..., min_length=3, max_length=40)
    side: Literal["long", "short"]
    reason: str = Field(default="控制台手动平掉跟单仓位", max_length=200)


class SignalPositionSyncRequest(BaseModel):
    channel_id: str | None = Field(default=None, min_length=2, max_length=64)


class PositionBindingItem(BaseModel):
    instrument: str = Field(..., min_length=3, max_length=40)
    side: Literal["long", "short"]
    target_kind: Literal["none", "signal", "strategy"]
    target_id: str | None = Field(default=None, max_length=80)


class PositionBindingsRequest(BaseModel):
    bindings: list[PositionBindingItem] = Field(default_factory=list)


class StrategySaveRequest(BaseModel):
    strategy: dict[str, object]


class BacktestRunRequest(BaseModel):
    instrument: str = Field(default="BTC-USDT-SWAP", description="OKX USDT 永续合约")
    preset_id: str | None = Field(default=None, description="可选内置策略模板 ID")
    strategy_name: str | None = Field(default=None, description="可选已保存策略名称")
    strategy: dict[str, object] | None = Field(default=None, description="可选直接传入策略定义")
    days: int = Field(default=180, ge=2, le=1825, description="未传 begin_ms/end_ms 时的默认回测天数")
    begin_ms: int | None = Field(default=None, description="可选起始毫秒时间戳")
    end_ms: int | None = Field(default=None, description="可选结束毫秒时间戳")
    initial: str = Field(default="10000")
    fee_rate: str = Field(default="0.0005")
    slippage_bps: str = Field(default="2")
    include_funding: bool = Field(default=True, description="是否计入历史资金费率")
    auto_fetch: bool = Field(default=True, description="数据库覆盖不足时是否自动向 OKX 公开接口补齐")
    save_history: bool = Field(default=True, description="是否保存本次回测摘要至历史记录")


class FundingArbRunRequest(BaseModel):
    instrument: str = Field(default="BTC-USDT-SWAP")
    days: int = Field(default=95, ge=2, le=1825)
    begin_ms: int | None = None
    end_ms: int | None = None
    initial: str = Field(default="10000")
    lookback_periods: int = Field(default=9, ge=1, le=300)
    entry_annualized_pct: str = Field(default="10")
    exit_annualized_pct: str = Field(default="2")
    exit_neg_streak: int = Field(default=2, ge=1, le=100)
    allocation_pct: str = Field(default="50")
    spot_fee_rate: str = Field(default="0.001")
    swap_fee_rate: str = Field(default="0.0005")
    slippage_bps: str = Field(default="2")
    auto_fetch: bool = Field(default=True)
    save_history: bool = Field(default=True)


class PortfolioRunRequest(BaseModel):
    instruments: list[str] = Field(
        default_factory=lambda: ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP", "BNB-USDT-SWAP"],
        min_length=1,
        max_length=30,
    )
    preset_id: str | None = Field(default="ema_cross_htf_4h")
    strategy_name: str | None = None
    strategy: dict[str, object] | None = None
    days: int = Field(default=180, ge=2, le=1825)
    begin_ms: int | None = None
    end_ms: int | None = None
    initial: str = Field(default="10000")
    fee_rate: str = Field(default="0.0005")
    slippage_bps: str = Field(default="2")
    include_funding: bool = Field(default=True)
    auto_fetch: bool = Field(default=True)
    save_history: bool = Field(default=True)


def _resolve_range(days: int, begin_ms: int | None, end_ms: int | None) -> tuple[int, int]:
    now_ms = int(time.time() * 1000)
    resolved_end = int(end_ms) if end_ms is not None else now_ms
    resolved_begin = int(begin_ms) if begin_ms is not None else resolved_end - days * 86400 * 1000
    if resolved_begin >= resolved_end:
        raise HTTPException(status_code=400, detail="结束时间必须晚于起始时间")
    return resolved_begin, resolved_end


def _resolve_strategy(
    store: StorageProtocol,
    *,
    inst: str,
    preset_id: str | None,
    strategy_name: str | None,
    raw_strategy: Mapping[str, object] | None,
    catalog=None,
) -> dict[str, object]:
    if raw_strategy is not None:
        strategy = dict(raw_strategy)
    elif preset_id:
        preset = preset_by_id(preset_id)
        if preset is None:
            raise HTTPException(status_code=404, detail=f"内置策略模板不存在：{preset_id}")
        strategy = preset_strategy(preset, inst)
    elif strategy_name:
        saved = store.get_record("strategy", strategy_name)
        if saved is None:
            raise HTTPException(status_code=404, detail=f"已保存策略不存在：{strategy_name}")
        strategy = dict(saved)
    else:
        raise HTTPException(status_code=400, detail="请提供 preset_id、strategy_name 或 strategy")
    strategy["instrument"] = inst
    try:
        if catalog is not None:
            validate_strategy(strategy, catalog=catalog)
        else:
            validate_strategy(strategy)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return strategy


class ExecutionInstanceCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    instrument: str = Field(default="BTC-USDT-SWAP")
    preset_id: str | None = Field(default=None)
    strategy_name: str | None = Field(default=None)
    strategy: dict[str, object] | None = Field(default=None)
    margin_mode: Literal["cross", "isolated"] = Field(default="cross")
    leverage: str | None = Field(default=None)
    warmup_bars: int = Field(default=300, ge=50, le=2000)
    sizing_mode: Literal["account_equity", "fixed_budget"] = Field(default="account_equity")
    budget_usdt: str | None = Field(default=None)


class ExecutionInstanceBudgetRequest(BaseModel):
    sizing_mode: Literal["account_equity", "fixed_budget"] = Field(default="account_equity")
    budget_usdt: str | None = Field(default=None)


class RiskPolicyUpdateRequest(BaseModel):
    policy: dict[str, object]


class KillSwitchRequest(BaseModel):
    active: bool
    reason: str = Field(default="", max_length=300)
    emergency_close_all: bool = Field(default=False)


class DirectOrderRequest(BaseModel):
    instrument: str
    action: Literal["open", "close"] = "open"
    direction: Literal["long", "short"] = "long"
    order_type: Literal["market", "limit"] = "market"
    size: str
    price: str = ""
    margin: Literal["cross", "isolated"] = "cross"
    stop_loss: str = ""
    take_profit: str = ""
    reason: str = ""
    leverage: str | None = None
    source: ExecutionSource = "manual"
    client_id: str | None = None


class CancelOrderRequest(BaseModel):
    instrument: str
    order_id: str = Field(..., min_length=1, max_length=80)
    source: ExecutionSource = "manual"


class SetLeverageRequest(BaseModel):
    instrument: str
    leverage: str = Field(..., min_length=1, max_length=20)
    margin_mode: Literal["cross", "isolated"] = "cross"
    source: ExecutionSource = "manual"


class AlgoOrderRequest(BaseModel):
    payload: dict[str, object]
    source: ExecutionSource = "manual"


class CancelAlgosRequest(BaseModel):
    items: list[dict[str, object]]
    source: ExecutionSource = "manual"


class ReviewNoteRequest(BaseModel):
    reason: str = Field(default="", max_length=4000)
    mistake: str = Field(default="", max_length=4000)
    tags: list[str] = Field(default_factory=list, max_length=32)
    risk_budget: str = Field(default="", max_length=40)


class IndicatorSaveRequest(BaseModel):
    source: str = Field(..., min_length=1, max_length=65536)
    language: Literal["pine", "coinpilot", "ai"] = "pine"
    identity: str | None = Field(default=None, max_length=80)
    expected_revision: int | None = Field(default=None, ge=1)
    revision_override: int | None = Field(default=None, ge=1)


def create_app(
    config: ServerConfig | None = None,
    *,
    store: StorageProtocol | None = None,
    okx: OkxPublicClient | None = None,
    private_clients: Mapping[Environment, OkxPrivateProtocol] | None = None,
    notifier: AlertNotifier | None = None,
    update_relay: UpdateRelay | None = None,
    icon_relay: AssetIconRelay | None = None,
    enable_telegram_bot: bool = True,
    signal_fetcher: HtmlFetcher | None = None,
) -> FastAPI:
    cfg = config or ServerConfig.from_env()
    owns_store = store is None
    owns_okx = okx is None
    owns_update_relay = update_relay is None
    owns_icon_relay = icon_relay is None
    db: StorageProtocol = store if store is not None else TimescaleStore(cfg.database_url)
    client: OkxPublicClient = okx if okx is not None else OkxPublicClient(cfg.okx_base_url)
    syncer = MarketSyncer(db, client, cfg)
    engine = ExecutionEngine(db, client, cfg, private_clients=private_clients, notifier=notifier)
    signal_follower = SignalFollowerManager(db, engine, cfg, fetcher=signal_fetcher)
    runtime_cfg = RuntimeConfigStore(db, cfg)
    tg_bot = TelegramBotController(
        engine,
        syncer,
        enabled=bool(cfg.telegram_bot_token and cfg.telegram_chat_id) and enable_telegram_bot and notifier is None,
        bot_token=cfg.telegram_bot_token,
        chat_id=cfg.telegram_chat_id,
        signal_follower=signal_follower,
    )
    relay_updates: UpdateRelay = update_relay if update_relay is not None else UpdateRelay()
    relay_icons: AssetIconRelay = icon_relay if icon_relay is not None else AssetIconRelay()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await asyncio.to_thread(db.initialize)
        await asyncio.to_thread(db.ensure_default_symbols, cfg.default_symbols)
        await asyncio.to_thread(signal_follower.ensure_default_channels)
        # 应用持久化在数据库中的运行时密钥与功能开关覆盖
        if private_clients is None:
            for env_name in ("demo", "live"):
                typed_env: Environment = env_name
                creds, source = await asyncio.to_thread(runtime_cfg.effective_okx, typed_env)
                if source != "env":
                    await engine.reload_credentials(typed_env, creds)
        if notifier is None:
            tg, tg_source = await asyncio.to_thread(runtime_cfg.effective_telegram)
            if tg_source != "env":
                engine.notifier.reconfigure(
                    enabled=tg.enabled,
                    telegram_bot_token=tg.bot_token,
                    telegram_chat_id=tg.chat_id,
                )
            if enable_telegram_bot:
                await tg_bot.reconfigure(enabled=tg.enabled, bot_token=tg.bot_token, chat_id=tg.chat_id)
        features = await asyncio.to_thread(runtime_cfg.effective_features)
        await syncer.reconfigure_runtime(
            sync_enabled=features["sync_enabled"],
            derivatives_enabled=features["derivatives_enabled"],
            spot_enabled=features["spot_enabled"],
            orderbook_enabled=features["orderbook_enabled"],
            sync_interval_seconds=features["sync_interval_seconds"],
            orderbook_interval_seconds=features["orderbook_interval_seconds"],
        )
        await engine.reconfigure_runtime(
            execution_enabled=features["execution_enabled"],
            execution_poll_seconds=features["execution_poll_seconds"],
        )
        await signal_follower.reconfigure_runtime(
            signal_follow_enabled=features["signal_follow_enabled"],
            signal_poll_seconds=features["signal_poll_seconds"],
        )
        syncer.start()
        engine.start()
        signal_follower.start()
        if enable_telegram_bot and notifier is None:
            tg_bot.start()
        try:
            yield
        finally:
            await tg_bot.stop()
            await signal_follower.stop()
            await engine.stop()
            await syncer.stop()
            if owns_icon_relay:
                await relay_icons.close()
            if owns_update_relay:
                await relay_updates.close()
            if owns_okx:
                await client.close()
            if owns_store:
                await asyncio.to_thread(db.close)

    app = FastAPI(
        title="CoinPilot AI · 币航量化后端与自动执行引擎",
        version=VERSION,
        description="基于 TimescaleDB (PostgreSQL) 的 7×24 加密行情采集、策略回测、OKX 自动化量化执行与风控急停服务。",
        lifespan=lifespan,
    )
    app.state.execution_engine = engine
    app.state.signal_follower = signal_follower
    app.state.telegram_bot = tg_bot

    def require_token(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> None:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 Bearer 认证令牌")
        if not hmac.compare_digest(credentials.credentials, cfg.api_token):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="认证令牌无效")

    auth = [Depends(require_token)]

    async def _ensure_spec(inst: str) -> dict[str, object]:
        spec = await asyncio.to_thread(db.get_instrument, inst)
        if spec is None:
            await syncer.sync_instruments()
            spec = await asyncio.to_thread(db.get_instrument, inst)
        if spec is None:
            raise HTTPException(status_code=404, detail=f"未找到 OKX USDT 永续合约规格：{inst}")
        return spec

    @app.get("/health", tags=["系统"])
    async def health() -> dict[str, object]:
        db_health = await asyncio.to_thread(db.health)
        sync_state = syncer.status()
        return {
            "status": "ok" if db_health["ok"] else "degraded",
            "version": VERSION,
            "database": db_health,
            "sync": {
                "enabled": sync_state["enabled"],
                "running": sync_state["running"],
                "syncing": sync_state["syncing"],
                "watched_symbols": sync_state["watched_symbols"],
                "cycles_completed": sync_state["cycles_completed"],
                "orderbook_cycles": sync_state["orderbook_cycles"],
            },
            "signal_follower": signal_follower.status(),
        }

    @app.get("/api/v1/sync/status", dependencies=auth, tags=["数据采集"])
    async def sync_status() -> dict[str, object]:
        candles = await asyncio.to_thread(db.candle_coverage)
        funding = await asyncio.to_thread(db.funding_coverage)
        spot_candles = await asyncio.to_thread(db.spot_candle_coverage)
        derivatives = await asyncio.to_thread(db.derivative_coverage)
        orderbooks = await asyncio.to_thread(db.orderbook_coverage)
        return {
            "sync": syncer.status(),
            "candle_coverage": candles,
            "spot_candle_coverage": spot_candles,
            "funding_coverage": funding,
            "derivative_coverage": derivatives,
            "orderbook_coverage": orderbooks,
        }

    @app.get("/api/v1/sync/symbols", dependencies=auth, tags=["数据采集"])
    async def list_symbols() -> dict[str, object]:
        return {"symbols": await asyncio.to_thread(db.list_watched_symbols), "bars": list(cfg.sync_bars)}

    @app.post("/api/v1/sync/symbols", dependencies=auth, tags=["数据采集"])
    async def add_symbol(req: SymbolRequest) -> dict[str, object]:
        try:
            inst = instrument_id(req.instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        symbols = await asyncio.to_thread(db.add_watched_symbol, inst)
        syncer.trigger_now()
        return {"added": inst, "symbols": symbols}

    @app.delete("/api/v1/sync/symbols/{instrument}", dependencies=auth, tags=["数据采集"])
    async def remove_symbol(instrument: str) -> dict[str, object]:
        try:
            inst = instrument_id(instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        symbols = await asyncio.to_thread(db.remove_watched_symbol, inst)
        return {"removed": inst, "symbols": symbols}

    @app.post("/api/v1/sync/trigger", dependencies=auth, tags=["数据采集"])
    async def trigger_sync() -> dict[str, object]:
        syncer.trigger_now()
        return {"triggered": True, "sync": syncer.status()}

    @app.get("/api/v1/server/config", dependencies=auth, tags=["服务端配置"])
    async def get_server_config() -> dict[str, object]:
        snapshot = await asyncio.to_thread(runtime_cfg.snapshot)
        return dict(snapshot)

    @app.put("/api/v1/server/config/okx/{env}", dependencies=auth, tags=["服务端配置"])
    async def update_server_okx(env: Environment, req: OkxCredentialsUpdateRequest) -> dict[str, object]:
        try:
            creds = await asyncio.to_thread(
                runtime_cfg.update_okx,
                env,
                api_key=req.api_key,
                secret_key=req.secret_key,
                passphrase=req.passphrase,
                clear=req.clear,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await engine.reload_credentials(env, creds)
        snapshot = await asyncio.to_thread(runtime_cfg.snapshot)
        return {"ok": True, "env": env, "config": dict(snapshot)}

    @app.post("/api/v1/server/config/okx/{env}/test", dependencies=auth, tags=["服务端配置"])
    async def test_server_okx(env: Environment) -> dict[str, object]:
        return await engine.test_credentials(env)

    @app.put("/api/v1/server/config/telegram", dependencies=auth, tags=["服务端配置"])
    async def update_server_telegram(req: TelegramConfigUpdateRequest) -> dict[str, object]:
        try:
            tg = await asyncio.to_thread(
                runtime_cfg.update_telegram,
                enabled=req.enabled,
                bot_token=req.bot_token,
                chat_id=req.chat_id,
                clear=req.clear,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        engine.notifier.reconfigure(
            enabled=tg.enabled,
            telegram_bot_token=tg.bot_token,
            telegram_chat_id=tg.chat_id,
        )
        if enable_telegram_bot and notifier is None:
            await tg_bot.reconfigure(enabled=tg.enabled, bot_token=tg.bot_token, chat_id=tg.chat_id)
        snapshot = await asyncio.to_thread(runtime_cfg.snapshot)
        return {"ok": True, "config": dict(snapshot)}

    @app.post("/api/v1/server/config/telegram/test", dependencies=auth, tags=["服务端配置"])
    async def test_server_telegram() -> dict[str, object]:
        ok, detail = await engine.notifier.send_test()
        return {"ok": ok, "detail": detail}

    @app.post("/api/v1/server/config/telegram/examples", dependencies=auth, tags=["服务端配置"])
    async def send_server_telegram_examples() -> dict[str, object]:
        tg, _ = await asyncio.to_thread(runtime_cfg.effective_telegram)
        if not (tg.bot_token and tg.chat_id):
            return {"ok": False, "sent": 0, "detail": "尚未配置 Telegram Bot Token 或 Chat ID"}
        temp_bot = TelegramBotController(
            engine,
            syncer,
            enabled=True,
            bot_token=tg.bot_token,
            chat_id=tg.chat_id,
            signal_follower=signal_follower,
        )
        try:
            ok, count = await temp_bot.send_sample_alerts()
        finally:
            await temp_bot.stop()
        return {"ok": ok, "sent": count, "detail": f"已发送 {count} 条提醒示例与交互菜单" if ok else "发送失败"}

    @app.put("/api/v1/server/config/features", dependencies=auth, tags=["服务端配置"])
    async def update_server_features(req: ServerFeaturesUpdateRequest) -> dict[str, object]:
        patch: dict[str, object] = req.model_dump(exclude_none=True)
        try:
            features = await asyncio.to_thread(runtime_cfg.update_features, patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await syncer.reconfigure_runtime(
            sync_enabled=features["sync_enabled"],
            derivatives_enabled=features["derivatives_enabled"],
            spot_enabled=features["spot_enabled"],
            orderbook_enabled=features["orderbook_enabled"],
            sync_interval_seconds=features["sync_interval_seconds"],
            orderbook_interval_seconds=features["orderbook_interval_seconds"],
        )
        await engine.reconfigure_runtime(
            execution_enabled=features["execution_enabled"],
            execution_poll_seconds=features["execution_poll_seconds"],
        )
        await signal_follower.reconfigure_runtime(
            signal_follow_enabled=features["signal_follow_enabled"],
            signal_poll_seconds=features["signal_poll_seconds"],
        )
        snapshot = await asyncio.to_thread(runtime_cfg.snapshot)
        return {"ok": True, "config": dict(snapshot)}

    @app.get("/api/v1/instruments", dependencies=auth, tags=["行情数据"])
    async def list_instruments(refresh: bool = False) -> dict[str, object]:
        if refresh:
            await syncer.sync_instruments()
        items = await asyncio.to_thread(db.list_instruments)
        if not items:
            await syncer.sync_instruments()
            items = await asyncio.to_thread(db.list_instruments)
        return {"count": len(items), "instruments": items}

    @app.get("/api/v1/candles", dependencies=auth, tags=["行情数据"])
    async def get_candles(
        instrument: str = Query(..., description="如 BTC-USDT-SWAP"),
        bar: str = Query(default="4H"),
        days: int = Query(default=30, ge=1, le=1825),
        begin_ms: int | None = None,
        end_ms: int | None = None,
        auto_fetch: bool = False,
    ) -> dict[str, object]:
        try:
            inst = instrument_id(instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if bar not in BARS:
            raise HTTPException(status_code=400, detail=f"无效周期：{bar}")
        b_ms, e_ms = _resolve_range(days, begin_ms, end_ms)
        if auto_fetch:
            await syncer.ensure_candles(inst, bar, b_ms, e_ms)
        rows = await asyncio.to_thread(db.get_candles, inst, bar, b_ms, e_ms)
        return {"instrument": inst, "bar": bar, "count": len(rows), "candles": rows}

    @app.get("/api/v1/funding-rates", dependencies=auth, tags=["行情数据"])
    async def get_funding_rates(
        instrument: str = Query(..., description="如 BTC-USDT-SWAP"),
        days: int = Query(default=95, ge=1, le=1825),
        begin_ms: int | None = None,
        end_ms: int | None = None,
        auto_fetch: bool = False,
    ) -> dict[str, object]:
        try:
            inst = instrument_id(instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        b_ms, e_ms = _resolve_range(days, begin_ms, end_ms)
        if auto_fetch:
            await syncer.ensure_funding(inst, b_ms, e_ms)
        rows = await asyncio.to_thread(db.get_funding_rates, inst, b_ms, e_ms)
        return {
            "instrument": inst,
            "count": len(rows),
            "rates": [{"funding_time": ts, "rate": str(rate)} for ts, rate in rows],
        }

    @app.get("/api/v1/spot-candles", dependencies=auth, tags=["行情数据"])
    async def get_spot_candles(
        instrument: str = Query(..., description="如 BTC-USDT 或 BTC-USDT-SWAP"),
        bar: str = Query(default="4H"),
        days: int = Query(default=90, ge=1, le=1825),
        begin_ms: int | None = None,
        end_ms: int | None = None,
    ) -> dict[str, object]:
        clean = instrument.strip().upper()
        spot_inst = clean[:-5] if clean.endswith("-SWAP") else clean
        if bar not in BARS:
            raise HTTPException(status_code=400, detail=f"无效周期：{bar}")
        b_ms, e_ms = _resolve_range(days, begin_ms, end_ms)
        rows = await asyncio.to_thread(db.get_spot_candles, spot_inst, bar, b_ms, e_ms)
        return {"instrument": spot_inst, "bar": bar, "count": len(rows), "candles": rows}

    @app.get("/api/v1/derivatives/metrics", dependencies=auth, tags=["行情数据"])
    async def get_derivative_metrics(
        instrument: str = Query(..., description="如 BTC-USDT-SWAP"),
        period: str = Query(default="5m", description="1m / 5m / 1H"),
        days: int = Query(default=7, ge=1, le=1825),
        begin_ms: int | None = None,
        end_ms: int | None = None,
    ) -> dict[str, object]:
        try:
            inst = instrument_id(instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if period not in ("1m", "5m", "1H"):
            raise HTTPException(status_code=400, detail="period 仅支持 1m、5m 或 1H")
        b_ms, e_ms = _resolve_range(days, begin_ms, end_ms)
        rows = await asyncio.to_thread(db.get_derivative_metrics, inst, period, b_ms, e_ms)
        return {"instrument": inst, "period": period, "count": len(rows), "metrics": rows}

    @app.get("/api/v1/orderbook/snapshots", dependencies=auth, tags=["行情数据"])
    async def get_orderbook_snapshots(
        instrument: str = Query(..., description="如 BTC-USDT-SWAP"),
        days: int = Query(default=1, ge=1, le=365),
        begin_ms: int | None = None,
        end_ms: int | None = None,
    ) -> dict[str, object]:
        try:
            inst = instrument_id(instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        b_ms, e_ms = _resolve_range(days, begin_ms, end_ms)
        rows = await asyncio.to_thread(db.get_orderbook_snapshots, inst, b_ms, e_ms)
        return {"instrument": inst, "count": len(rows), "snapshots": rows}

    @app.get("/api/v1/presets", dependencies=auth, tags=["策略库"])
    async def list_presets() -> dict[str, object]:
        return {
            "presets": [
                {
                    "id": p.id,
                    "name": p.name,
                    "category": p.category,
                    "description": p.description,
                    "strategy": p.strategy,
                }
                for p in BUILTIN_STRATEGIES
            ]
        }

    @app.get("/api/v1/strategies", dependencies=auth, tags=["策略库"])
    async def list_strategies(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, object]:
        rows = await asyncio.to_thread(db.list_records, "strategy", "global", limit)
        return {"strategies": [{"name": key, "strategy": body} for key, body in rows]}

    @app.put("/api/v1/strategies/{name}", dependencies=auth, tags=["策略库"])
    async def save_strategy(name: str, req: StrategySaveRequest) -> dict[str, object]:
        clean_name = name.strip()
        if not clean_name:
            raise HTTPException(status_code=400, detail="策略名称不能为空")
        payload = dict(req.strategy)
        payload["name"] = clean_name
        try:
            validate_strategy(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        saved = await asyncio.to_thread(db.put_record, "strategy", clean_name, payload)
        return {"name": clean_name, "strategy": saved}

    @app.delete("/api/v1/strategies/{name}", dependencies=auth, tags=["策略库"])
    async def delete_strategy(name: str) -> dict[str, object]:
        deleted = await asyncio.to_thread(db.delete_record, "strategy", name.strip())
        if not deleted:
            raise HTTPException(status_code=404, detail="策略不存在")
        return {"deleted": name.strip()}

    @app.post("/api/v1/backtest/run", dependencies=auth, tags=["回测引擎"])
    async def run_single_backtest(req: BacktestRunRequest) -> dict[str, object]:
        try:
            inst = instrument_id(req.instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        catalog = await asyncio.to_thread(load_cloud_catalog, db)
        strategy = _resolve_strategy(
            db, inst=inst, preset_id=req.preset_id, strategy_name=req.strategy_name, raw_strategy=req.strategy, catalog=catalog
        )
        bar = str(strategy["bar"])
        b_ms, e_ms = _resolve_range(req.days, req.begin_ms, req.end_ms)
        spec = await _ensure_spec(inst)
        if req.auto_fetch:
            await syncer.ensure_candles(inst, bar, b_ms, e_ms)
            if req.include_funding:
                await syncer.ensure_funding(inst, b_ms, shift(e_ms, bar))
        rows = await asyncio.to_thread(db.get_candles, inst, bar, b_ms, e_ms)
        if len(rows) < 2:
            raise HTTPException(status_code=400, detail=f"{inst} {bar} 区间内已收盘 K 线不足（{len(rows)} 根）")
        funding_rows = (
            await asyncio.to_thread(db.get_funding_rates, inst, rows[0][0], shift(rows[-1][0], bar))
            if req.include_funding
            else None
        )
        try:
            result = await asyncio.to_thread(
                run_backtest,
                rows,
                strategy,
                spec,
                initial=req.initial,
                fee_rate=req.fee_rate,
                slippage_bps=req.slippage_bps,
                funding_rates=funding_rows,
                catalog=catalog,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        encoded = json_safe(result)
        assert isinstance(encoded, dict)
        record_id: str | None = None
        if req.save_history:
            record_id = await asyncio.to_thread(
                db.append_record,
                "backtest",
                {
                    "version": 2,
                    "kind": "single",
                    "instrument": inst,
                    "strategy": strategy,
                    "summary": encoded["summary"],
                    "coverage": encoded["coverage"],
                    "assumptions": encoded["assumptions"],
                },
            )
        return {"record_id": record_id, "instrument": inst, "result": encoded}

    @app.post("/api/v1/backtest/funding-arb", dependencies=auth, tags=["回测引擎"])
    async def run_funding_arb(req: FundingArbRunRequest) -> dict[str, object]:
        try:
            inst = instrument_id(req.instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        b_ms, e_ms = _resolve_range(req.days, req.begin_ms, req.end_ms)
        if req.auto_fetch:
            await syncer.ensure_funding(inst, b_ms, e_ms)
        rates = await asyncio.to_thread(db.get_funding_rates, inst, b_ms, e_ms)
        if len(rates) < 2:
            raise HTTPException(status_code=400, detail=f"{inst} 区间内历史资金费率不足（{len(rates)} 期）")
        arb_cfg: dict[str, object] = {
            "lookback_periods": req.lookback_periods,
            "entry_annualized_pct": req.entry_annualized_pct,
            "exit_annualized_pct": req.exit_annualized_pct,
            "exit_neg_streak": req.exit_neg_streak,
            "allocation_pct": req.allocation_pct,
            "spot_fee_rate": req.spot_fee_rate,
            "swap_fee_rate": req.swap_fee_rate,
            "slippage_bps": req.slippage_bps,
        }
        try:
            result = await asyncio.to_thread(run_funding_arb_backtest, rates, arb_cfg, initial=req.initial)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        encoded = json_safe(result)
        assert isinstance(encoded, dict)
        record_id: str | None = None
        if req.save_history:
            record_id = await asyncio.to_thread(
                db.append_record,
                "backtest",
                {
                    "version": 2,
                    "kind": "funding_arb",
                    "instrument": inst,
                    "config": arb_cfg,
                    "summary": encoded["summary"],
                    "coverage": encoded["coverage"],
                    "assumptions": encoded["assumptions"],
                },
            )
        return {"record_id": record_id, "instrument": inst, "result": encoded}

    @app.post("/api/v1/backtest/portfolio", dependencies=auth, tags=["回测引擎"])
    async def run_portfolio(req: PortfolioRunRequest) -> dict[str, object]:
        symbols: list[str] = []
        for raw_sym in req.instruments:
            try:
                sym = instrument_id(raw_sym)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if sym not in symbols:
                symbols.append(sym)
        catalog = await asyncio.to_thread(load_cloud_catalog, db)
        strategy = _resolve_strategy(
            db, inst=symbols[0], preset_id=req.preset_id, strategy_name=req.strategy_name, raw_strategy=req.strategy, catalog=catalog
        )
        bar = str(strategy["bar"])
        b_ms, e_ms = _resolve_range(req.days, req.begin_ms, req.end_ms)

        datasets: dict[str, list[object]] = {}
        specs_map: dict[str, dict[str, object]] = {}
        funding_map: dict[str, list[tuple[int, Decimal]]] = {}
        for sym in symbols:
            specs_map[sym] = await _ensure_spec(sym)
            if req.auto_fetch:
                await syncer.ensure_candles(sym, bar, b_ms, e_ms)
                if req.include_funding:
                    await syncer.ensure_funding(sym, b_ms, shift(e_ms, bar))
            rows = await asyncio.to_thread(db.get_candles, sym, bar, b_ms, e_ms)
            if len(rows) < 2:
                raise HTTPException(status_code=400, detail=f"{sym} {bar} 区间内已收盘 K 线不足（{len(rows)} 根）")
            datasets[sym] = list(rows)
            if req.include_funding:
                funding_map[sym] = (
                    await asyncio.to_thread(db.get_funding_rates, sym, rows[0][0], shift(rows[-1][0], bar))
                )

        try:
            result = await asyncio.to_thread(
                run_portfolio_backtest,
                datasets,
                strategy,
                specs_map,
                initial=req.initial,
                fee_rate=req.fee_rate,
                slippage_bps=req.slippage_bps,
                funding_rates_by_symbol=funding_map if req.include_funding else None,
                catalog=catalog,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        encoded = json_safe(result)
        assert isinstance(encoded, dict)
        record_id: str | None = None
        if req.save_history:
            record_id = await asyncio.to_thread(
                db.append_record,
                "backtest",
                {
                    "version": 2,
                    "kind": "portfolio",
                    "instruments": symbols,
                    "strategy": strategy,
                    "summary": encoded["summary"],
                    "coverage": encoded["coverage"],
                    "assumptions": encoded["assumptions"],
                },
            )
        return {"record_id": record_id, "instruments": symbols, "result": encoded}

    relay_cache: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[float, list[object]]] = {}

    def _relay_ttl(path: str) -> float:
        if path in ("/api/v5/market/tickers", "/api/v5/market/ticker", "/api/v5/market/candles"):
            return 2.0
        if path in ("/api/v5/market/books", "/api/v5/market/trades"):
            return 1.0
        if path in ("/api/v5/public/funding-rate", "/api/v5/public/open-interest",
                    "/api/v5/public/mark-price", "/api/v5/market/index-tickers"):
            return 10.0
        return 0.0

    def _candle_to_okx(row: CandleRow) -> list[str]:
        return [
            str(row[0]),
            str(row[1]),
            str(row[2]),
            str(row[3]),
            str(row[4]),
            str(row[5]),
            str(row[6]),
            str(row[7]),
            str(row[8]),
        ]

    @app.get("/api/v1/backtest/history", dependencies=auth, tags=["回测引擎"])
    async def backtest_history(limit: int = Query(default=30, ge=1, le=200)) -> dict[str, object]:
        rows = await asyncio.to_thread(db.list_records, "backtest", "global", limit)
        return {"items": [{"id": key, **body} for key, body in rows]}

    @app.get("/api/v1/okx/public", dependencies=auth, tags=["实时盘面中转"])
    async def okx_public_relay(request: Request, path: str = Query(..., description="白名单内的 OKX 公开路径")) -> dict[str, object]:
        if path not in PUBLIC_RELAY_PATHS:
            raise HTTPException(status_code=403, detail=f"禁止中转非公开或非白名单路径：{path}")
        params = {k: v for k, v in request.query_params.items() if k != "path" and v != ""}

        # 1. 全量永续合约规格优先命中 TimescaleDB 缓存。
        if path == "/api/v5/public/instruments" and params.get("instType") == "SWAP" and not params.get("instId"):
            cached_specs = await asyncio.to_thread(db.list_instruments)
            if cached_specs:
                return {"code": "0", "msg": "", "data": cached_specs, "source": "cloud_db"}

        # 2. 主图历史 K 线分页优先命中 TimescaleDB（连续完整覆盖时直接秒回，否则向 OKX 拉取并顺手入库）。
        if path == "/api/v5/market/history-candles":
            raw_inst = params.get("instId", "")
            raw_bar = params.get("bar", "")
            raw_after = params.get("after", "")
            if raw_inst and raw_bar in BARS and raw_after.isdigit():
                try:
                    limit = max(1, min(int(params.get("limit", "100")), 300))
                except ValueError:
                    limit = 100
                after_ms = int(raw_after)
                begin_ms = shift(after_ms, raw_bar, -limit)
                end_ms = after_ms - 1
                db_rows = await asyncio.to_thread(db.get_candles, raw_inst, raw_bar, begin_ms, end_ms)
                if len(db_rows) >= limit and all(
                    contiguous(a[0], b[0], raw_bar) for a, b in zip(db_rows[-limit:], db_rows[-limit + 1:])
                ):
                    selected = list(reversed(db_rows[-limit:]))
                    return {
                        "code": "0",
                        "msg": "",
                        "data": [_candle_to_okx(row) for row in selected],
                        "source": "cloud_db",
                    }

        # 3. 高频实时公开接口短 TTL 内存缓存。
        ttl = _relay_ttl(path)
        cache_key = (path, tuple(sorted(params.items())))
        now_mono = time.monotonic()
        if ttl > 0:
            cached = relay_cache.get(cache_key)
            if cached is not None and now_mono - cached[0] <= ttl:
                return {"code": "0", "msg": "", "data": cached[1], "source": "cloud_cache"}

        try:
            data = await client.fetch_public_raw(path, params)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"云端上游行情请求失败：{exc}") from exc

        if ttl > 0:
            relay_cache[cache_key] = (now_mono, data)
            if len(relay_cache) > 512:
                cutoff = now_mono - 30.0
                for old_key in [k for k, (stamp, _) in relay_cache.items() if stamp < cutoff]:
                    relay_cache.pop(old_key, None)

        # 顺手将拉取到的已收盘历史 K 线缓存进 TimescaleDB，加速后续拖动与回测。
        if path in ("/api/v5/market/history-candles", "/api/v5/market/candles"):
            raw_inst = params.get("instId", "")
            raw_bar = params.get("bar", "")
            if raw_inst and raw_bar in BARS:
                closed_rows: list[CandleRow] = []
                for item in data:
                    try:
                        parsed = candle(item)
                    except (TypeError, ValueError):
                        continue
                    if parsed[8] == 1:
                        closed_rows.append(parsed)
                if closed_rows:
                    await asyncio.to_thread(db.upsert_candles, raw_inst, raw_bar, closed_rows, "okx")

        return {"code": "0", "msg": "", "data": data, "source": "cloud_relay"}

    @app.websocket("/api/v1/ws/okx/{group}")
    async def okx_ws_relay(websocket: WebSocket, group: str) -> None:
        if group not in ("public", "business"):
            await websocket.close(code=1008, reason="unsupported channel group")
            return
        header_auth = websocket.headers.get("authorization", "")
        bearer_token = header_auth[7:].strip() if header_auth.lower().startswith("bearer ") else ""
        query_token = websocket.query_params.get("token", "").strip()
        supplied = bearer_token or query_token
        if not supplied or not hmac.compare_digest(supplied, cfg.api_token):
            await websocket.close(code=1008, reason="unauthorized")
            return

        await websocket.accept()
        upstream_url = f"wss://ws.okx.com/ws/v5/{group}"
        try:
            async with ws_connect(upstream_url, open_timeout=10, ping_interval=None) as upstream:
                async def client_to_upstream() -> None:
                    while True:
                        message = await websocket.receive_text()
                        await upstream.send(message)

                async def upstream_to_client() -> None:
                    async for message in upstream:
                        if isinstance(message, bytes):
                            await websocket.send_bytes(message)
                        else:
                            await websocket.send_text(message)

                c2u = asyncio.create_task(client_to_upstream())
                u2c = asyncio.create_task(upstream_to_client())
                done, pending = await asyncio.wait({c2u, u2c}, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                for task in done:
                    exc = task.exception()
                    if exc is not None and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                        logger.debug("WS 中继结束：%s", exc)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception as exc:
            logger.warning("OKX WS 中继连接失败 (%s)：%s", group, exc)
            try:
                await websocket.close(code=1011, reason="upstream error")
            except Exception:
                pass

    @app.get("/api/v1/execution/{env}/status", dependencies=auth, tags=["量化自动执行"])
    async def execution_status(env: Environment) -> dict[str, object]:
        return await engine.status_summary(env)

    @app.get("/api/v1/execution/{env}/risk", dependencies=auth, tags=["量化自动执行"])
    async def execution_get_risk(env: Environment) -> dict[str, object]:
        policy = await asyncio.to_thread(engine.get_risk_policy, env)
        return {"env": env, "policy": policy.to_dict()}

    @app.put("/api/v1/execution/{env}/risk", dependencies=auth, tags=["量化自动执行"])
    async def execution_update_risk(env: Environment, req: RiskPolicyUpdateRequest) -> dict[str, object]:
        try:
            policy = await engine.update_risk_policy(env, req.policy)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"env": env, "policy": policy.to_dict()}

    @app.post("/api/v1/execution/{env}/kill-switch", dependencies=auth, tags=["量化自动执行"])
    async def execution_kill_switch(env: Environment, req: KillSwitchRequest) -> dict[str, object]:
        result = await engine.trigger_kill_switch(
            env,
            req.active,
            reason=req.reason,
            emergency_close_all=req.emergency_close_all,
        )
        if req.active:
            paused_channels = await signal_follower.pause_env_channels(env, req.reason)
            result["paused_signal_channels"] = paused_channels
        return result

    @app.get("/api/v1/execution/{env}/instances", dependencies=auth, tags=["量化自动执行"])
    async def execution_list_instances(env: Environment) -> dict[str, object]:
        items = await asyncio.to_thread(engine.list_instances, env)
        return {"env": env, "items": items}

    @app.post("/api/v1/execution/{env}/instances", dependencies=auth, tags=["量化自动执行"])
    async def execution_create_instance(env: Environment, req: ExecutionInstanceCreateRequest) -> dict[str, object]:
        try:
            inst = instrument_id(req.instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        catalog = await asyncio.to_thread(load_cloud_catalog, db)
        strategy = _resolve_strategy(
            db,
            inst=inst,
            preset_id=req.preset_id,
            strategy_name=req.strategy_name,
            raw_strategy=req.strategy,
            catalog=catalog,
        )
        try:
            created = await engine.create_instance(
                env,
                name=req.name,
                instrument=inst,
                strategy=strategy,
                margin_mode=req.margin_mode,
                leverage=req.leverage,
                warmup_bars=req.warmup_bars,
                sizing_mode=req.sizing_mode,
                budget_usdt=req.budget_usdt,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"item": created}

    @app.put("/api/v1/execution/{env}/instances/{instance_id}/budget", dependencies=auth, tags=["量化自动执行"])
    async def execution_update_instance_budget(
        env: Environment,
        instance_id: str,
        req: ExecutionInstanceBudgetRequest,
    ) -> dict[str, object]:
        try:
            item = await engine.update_instance_budget(
                env,
                instance_id,
                sizing_mode=req.sizing_mode,
                budget_usdt=req.budget_usdt,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"item": item}

    @app.post("/api/v1/execution/{env}/instances/{instance_id}/{action}", dependencies=auth, tags=["量化自动执行"])
    async def execution_instance_action(
        env: Environment,
        instance_id: str,
        action: Literal["start", "pause", "resume", "stop", "reduce_only", "reset", "step"],
    ) -> dict[str, object]:
        try:
            if action == "start":
                return {"item": await engine.start_instance(env, instance_id)}
            if action == "step":
                return {"result": await engine.step_instance(env, instance_id)}
            return {"item": await engine.transition_instance(env, instance_id, action)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/v1/execution/{env}/instances/{instance_id}", dependencies=auth, tags=["量化自动执行"])
    async def execution_delete_instance(env: Environment, instance_id: str) -> dict[str, object]:
        try:
            deleted = await engine.delete_instance(env, instance_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail=f"策略实例不存在：{instance_id}")
        return {"deleted": instance_id}

    @app.post("/api/v1/execution/{env}/orders", dependencies=auth, tags=["量化自动执行"])
    async def execution_submit_order(env: Environment, req: DirectOrderRequest) -> dict[str, object]:
        draft = OrderDraft(
            instrument=req.instrument,
            action=req.action,
            direction=req.direction,
            order_type=req.order_type,
            size=req.size,
            price=req.price,
            margin=req.margin,
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
            reason=req.reason,
            source=req.source,
        )
        lev = Decimal(req.leverage) if req.leverage else None
        try:
            result = await engine.execute_order(
                env,
                draft,
                source=req.source,
                reason=req.reason,
                client_id=req.client_id,
                leverage=lev,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"order": result}

    @app.get("/api/v1/execution/{env}/orders", dependencies=auth, tags=["量化自动执行"])
    async def execution_list_orders(env: Environment, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, object]:
        items = await asyncio.to_thread(engine.list_orders, env, limit)
        return {"env": env, "items": items}

    @app.post("/api/v1/execution/{env}/reconcile", dependencies=auth, tags=["量化自动执行"])
    async def execution_reconcile(env: Environment) -> dict[str, object]:
        result = await engine.reconcile_env(env)
        sig_result = await signal_follower.reconcile_positions(env)
        result["signal_reconcile"] = sig_result
        return result

    @app.get("/api/v1/execution/{env}/audit", dependencies=auth, tags=["量化自动执行"])
    async def execution_audit_logs(env: Environment, limit: int = Query(default=100, ge=1, le=200)) -> dict[str, object]:
        items = await asyncio.to_thread(engine.list_audit_logs, env, limit)
        return {"env": env, "items": items}

    @app.get("/api/v1/signals/channels", dependencies=auth, tags=["信号跟单"])
    async def signals_list_channels() -> dict[str, object]:
        items = await asyncio.to_thread(signal_follower.list_channels)
        return {"status": signal_follower.status(), "items": items}

    @app.post("/api/v1/signals/channels", dependencies=auth, tags=["信号跟单"])
    async def signals_upsert_channel(req: SignalChannelUpsertRequest) -> dict[str, object]:
        try:
            item = await asyncio.to_thread(
                signal_follower.upsert_channel,
                req.model_dump(exclude_none=False),
                channel_id_override=req.channel_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"item": item}

    @app.put("/api/v1/signals/channels/{channel_id}", dependencies=auth, tags=["信号跟单"])
    async def signals_update_channel(channel_id: str, req: SignalChannelPatchRequest) -> dict[str, object]:
        try:
            item = await asyncio.to_thread(signal_follower.update_channel, channel_id, req.patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"item": item}

    @app.delete("/api/v1/signals/channels/{channel_id}", dependencies=auth, tags=["信号跟单"])
    async def signals_delete_channel(channel_id: str) -> dict[str, object]:
        deleted = await asyncio.to_thread(signal_follower.delete_channel, channel_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"信号频道不存在：{channel_id}")
        return {"deleted": channel_id}

    @app.post("/api/v1/signals/channels/{channel_id}/poll", dependencies=auth, tags=["信号跟单"])
    async def signals_poll_channel(channel_id: str, dry_run: bool = Query(default=False)) -> dict[str, object]:
        try:
            return await signal_follower.poll_channel(channel_id, dry_run=dry_run)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/v1/signals/events", dependencies=auth, tags=["信号跟单"])
    async def signals_list_events(
        channel_id: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, object]:
        items = await asyncio.to_thread(signal_follower.list_events, channel_id=channel_id, limit=limit)
        return {"items": items}

    @app.get("/api/v1/signals/positions/{env}", dependencies=auth, tags=["信号跟单"])
    async def signals_list_positions(env: Environment) -> dict[str, object]:
        items = await asyncio.to_thread(signal_follower.list_positions, env)
        return {"env": env, "items": items}

    @app.post("/api/v1/signals/positions/{env}/sync", dependencies=auth, tags=["信号跟单"])
    async def signals_sync_positions(
        env: Environment,
        req: SignalPositionSyncRequest | None = None,
    ) -> dict[str, object]:
        try:
            return await signal_follower.sync_exchange_positions(
                env,
                channel_id=req.channel_id if req is not None else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/signals/positions/{env}/close", dependencies=auth, tags=["信号跟单"])
    async def signals_close_position(env: Environment, req: SignalPositionCloseRequest) -> dict[str, object]:
        try:
            result = await signal_follower.close_tracked_position(
                env,
                req.channel_id,
                req.instrument,
                req.side,
                reason=req.reason,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"result": result}

    @app.get("/api/v1/execution/{env}/account", dependencies=auth, tags=["量化自动执行"])
    async def execution_account(env: Environment) -> dict[str, object]:
        return await engine.account_snapshot(env)

    @app.get("/api/v1/execution/{env}/equity-history", dependencies=auth, tags=["量化自动执行"])
    async def execution_equity_history(
        env: Environment,
        days: int = Query(default=30, ge=1, le=90),
    ) -> dict[str, object]:
        return await engine.equity_history(env, days=days)

    @app.get("/api/v1/execution/{env}/positions/live", dependencies=auth, tags=["量化自动执行"])
    async def execution_live_positions(env: Environment) -> dict[str, object]:
        try:
            return await signal_follower.list_live_exchange_positions(env)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/execution/{env}/positions/bind", dependencies=auth, tags=["量化自动执行"])
    async def execution_bind_positions(env: Environment, req: PositionBindingsRequest) -> dict[str, object]:
        try:
            return await signal_follower.apply_position_bindings(
                env,
                [item.model_dump() for item in req.bindings],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/execution/{env}/leverage", dependencies=auth, tags=["量化自动执行"])
    async def execution_get_leverage(
        env: Environment,
        instrument: str = Query(..., min_length=1),
        margin_mode: Literal["cross", "isolated"] = Query(default="cross"),
    ) -> dict[str, object]:
        try:
            return await engine.get_leverage(env, instrument, margin_mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/execution/{env}/cancel-order", dependencies=auth, tags=["量化自动执行"])
    async def execution_cancel_order(env: Environment, req: CancelOrderRequest) -> dict[str, object]:
        try:
            return await engine.cancel_order(env, req.instrument, req.order_id, source=req.source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/execution/{env}/set-leverage", dependencies=auth, tags=["量化自动执行"])
    async def execution_set_leverage(env: Environment, req: SetLeverageRequest) -> dict[str, object]:
        try:
            return await engine.set_leverage(env, req.instrument, req.leverage, req.margin_mode, source=req.source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/execution/{env}/algo-order", dependencies=auth, tags=["量化自动执行"])
    async def execution_algo_order(env: Environment, req: AlgoOrderRequest) -> dict[str, object]:
        try:
            return await engine.place_algo_order(env, req.payload, source=req.source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/execution/{env}/cancel-algos", dependencies=auth, tags=["量化自动执行"])
    async def execution_cancel_algos(env: Environment, req: CancelAlgosRequest) -> dict[str, object]:
        try:
            return await engine.cancel_algo_orders(env, req.items, source=req.source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/execution/{env}/history", dependencies=auth, tags=["量化自动执行"])
    async def execution_history(
        env: Environment,
        begin_ms: int = Query(..., ge=0),
        end_ms: int = Query(..., ge=1),
        instrument: str | None = Query(default=None),
    ) -> dict[str, object]:
        if begin_ms >= end_ms:
            raise HTTPException(status_code=400, detail="结束时间必须晚于起始时间")
        try:
            return await engine.history_snapshot(env, begin_ms, end_ms, instrument)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/execution/{env}/review", dependencies=auth, tags=["交易复盘"])
    async def execution_review(
        env: Environment,
        begin_ms: int = Query(..., ge=0),
        end_ms: int = Query(..., ge=1),
        instrument: str | None = Query(default=None),
        sync: bool = Query(default=False),
    ) -> dict[str, object]:
        if begin_ms >= end_ms:
            raise HTTPException(status_code=400, detail="结束时间必须晚于起始时间")
        try:
            return await engine.review_snapshot(env, begin_ms, end_ms, inst_id=instrument, sync_exchange=sync)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/v1/execution/{env}/review/notes/{trade_id:path}", dependencies=auth, tags=["交易复盘"])
    async def execution_save_review_note(
        env: Environment,
        trade_id: str,
        req: ReviewNoteRequest,
    ) -> dict[str, object]:
        try:
            return await asyncio.to_thread(
                engine.save_review_note,
                env,
                trade_id,
                {
                    "reason": req.reason,
                    "mistake": req.mistake,
                    "tags": list(req.tags),
                    "risk_budget": req.risk_budget,
                },
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/indicators", dependencies=auth, tags=["自定义指标"])
    async def indicators_list() -> dict[str, object]:
        items = await asyncio.to_thread(list_cloud_indicators, db)
        return {"items": items}

    @app.post("/api/v1/indicators", dependencies=auth, tags=["自定义指标"])
    async def indicators_save(req: IndicatorSaveRequest) -> dict[str, object]:
        try:
            record = await asyncio.to_thread(
                save_cloud_indicator,
                db,
                source=req.source,
                language=req.language,
                identity=req.identity,
                expected_revision=req.expected_revision,
                revision_override=req.revision_override,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"indicator": record}

    @app.delete("/api/v1/indicators/{identity}", dependencies=auth, tags=["自定义指标"])
    async def indicators_delete(identity: str) -> dict[str, object]:
        try:
            deleted = await asyncio.to_thread(delete_cloud_indicator, db, identity)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if deleted == 0:
            raise HTTPException(status_code=404, detail="云端自定义指标不存在")
        return {"deleted": identity, "revisions_removed": deleted}

    @app.get("/api/v1/assets/icon/{symbol}", dependencies=auth, tags=["静态资源中转"])
    async def assets_icon(symbol: str) -> Response:
        try:
            png = await relay_icons.fetch_icon(symbol)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except UpdateRelayError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/v1/updates/latest", dependencies=auth, tags=["软件更新中转"])
    async def updates_latest(refresh: bool = Query(default=False)) -> dict[str, object]:
        try:
            return await relay_updates.latest_release(refresh=refresh)
        except UpdateRelayError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    @app.get("/api/v1/updates/asset", dependencies=auth, tags=["软件更新中转"])
    async def updates_asset(
        tag: str = Query(..., min_length=2, max_length=40),
        name: str = Query(..., min_length=5, max_length=120),
    ) -> StreamingResponse:
        try:
            content_length, stream = await relay_updates.open_asset_stream(tag, name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except UpdateRelayError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        headers: dict[str, str] = {"Cache-Control": "no-store"}
        if content_length is not None:
            headers["Content-Length"] = str(content_length)
        return StreamingResponse(stream, media_type="application/octet-stream", headers=headers)

    @app.websocket("/api/v1/ws/execution")
    async def execution_events_ws(websocket: WebSocket) -> None:
        header_auth = websocket.headers.get("authorization", "")
        bearer_token = header_auth[7:].strip() if header_auth.lower().startswith("bearer ") else ""
        query_token = websocket.query_params.get("token", "").strip()
        supplied = bearer_token or query_token
        if not supplied or not hmac.compare_digest(supplied, cfg.api_token):
            await websocket.close(code=1008, reason="unauthorized")
            return
        await websocket.accept()
        queue = engine.notifier.subscribe()
        try:
            for recent in engine.notifier.recent_events[-20:]:
                await websocket.send_json(recent)
            while True:
                event = await queue.get()
                await websocket.send_json(event)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            engine.notifier.unsubscribe(queue)

    return app
