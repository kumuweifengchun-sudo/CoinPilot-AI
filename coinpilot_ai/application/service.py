"""由应用持有的共享后台服务：公开行情走云端优先中转，全部私有账户/下单/历史/AI 执行统一路由至云端服务器。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from decimal import Decimal
import math
from pathlib import Path
import sqlite3
import time
from typing import Literal, Protocol

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from coinpilot_ai.ai.engine import AiChatService
from coinpilot_ai.ai.providers.base import ProviderConfig
from coinpilot_ai.ai.providers.manager import ProviderManager
from coinpilot_ai.ai.store import AiChatStore
from coinpilot_ai.ai.tools.base import AiPermissionMode
from coinpilot_ai.ai.tools.builtin import build_registry
from coinpilot_ai.ai.transport import AiStreamTransport
from coinpilot_ai.charts.state import ChartBook
from coinpilot_ai.core.credentials import CredentialVault
from coinpilot_ai.core.store import Store
from coinpilot_ai.indicators.catalog import IndicatorCatalog
from coinpilot_ai.indicators.store import IndicatorLibrary
from coinpilot_ai.integrations.backend import (
    CloudBackendClient,
    DEFAULT_BACKEND_URL,
    PublicMarketApi,
    normalize_backend_url,
)
from coinpilot_ai.integrations.transport import ApiError, JsonTransport
from coinpilot_ai.market.buffer import CandleBuffer
from coinpilot_ai.market.cache import MarketCache
from coinpilot_ai.market.candles import ChartFeed
from coinpilot_ai.market.client import MarketClient
from coinpilot_ai.market.derivatives import DerivativeMonitor
from coinpilot_ai.market.intervals import BARS
from coinpilot_ai.market.jobs import WorkQueue
from coinpilot_ai.review.journal import aggregate, summarize
from coinpilot_ai.trading.models import OrderDraft, account_balance_metrics, instrument_id, number
from coinpilot_ai.trading.risk_policy import (
    ExecutionSource,
    RiskAccountSnapshot,
    RiskOrderContext,
    RiskPolicy,
    evaluate_risk,
)

ExecCallback = Callable[[dict[str, object] | None, ApiError | None], None]


class VaultProtocol(Protocol):
    def read(self, key: str, /) -> object: ...


class _WritableVault(VaultProtocol, Protocol):
    def write(self, key: str, value: Mapping[str, object], /) -> None: ...
    def delete(self, key: str, /) -> None: ...


class CockpitService(QObject):
    updated = pyqtSignal(str)
    message = pyqtSignal(str)

    @property
    def market_cache(self) -> MarketCache:
        if self._market_cache is None:
            self._market_cache = MarketCache(self.store.path.with_suffix(".candles-v2.sqlite3"))
        return self._market_cache

    def __init__(
        self,
        config: Mapping[str, object],
        data_path: Path | str,
        cache_dir: Path | str,
        parent: QObject | None = None,
        *,
        vault: VaultProtocol | None = None,
        autostart: bool = True,
    ) -> None:
        super().__init__(parent)
        self.config = dict(config)
        self.store = Store(Path(data_path))
        self.indicator_catalog = IndicatorCatalog()
        self.indicator_library = IndicatorLibrary(self.store, self.indicator_catalog)
        self.indicator_library.load()
        self.chart_book = ChartBook(self.store, self, catalog=self.indicator_catalog, service=self)
        self._market_cache: MarketCache | None = None
        self.io = WorkQueue(self, workers=1)
        self.compute = WorkQueue(self, workers=2)
        self.vault: VaultProtocol = vault if vault is not None else CredentialVault(str(data_path))
        self.running = False

        watchlist: list[str] = []
        for i in range(1, 4):
            raw = config.get(f"symbol{i}")
            if isinstance(raw, str) and raw.strip():
                try:
                    watchlist.append(instrument_id(raw))
                except ValueError:
                    pass
        self.settings: dict[str, object] = self.store.get(
            "settings",
            "workbench",
            {
                "environment": "demo",
                "watchlist": list(dict.fromkeys(watchlist)) or ["BTC-USDT-SWAP"],
            },
        )
        raw_env = self.settings.get("environment")
        if raw_env not in ("demo", "live"):
            raw_env = "demo"
            self.settings["environment"] = "demo"
        self.environment: Literal["demo", "live"] = "live" if raw_env == "live" else "demo"
        raw_watch = self.settings.get("watchlist")
        clean_watch = list(raw_watch) if isinstance(raw_watch, list) and raw_watch else ["BTC-USDT-SWAP"]
        self.settings["watchlist"] = clean_watch
        self.selected: str = str(clean_watch[0])
        self.bar: str = "15m"
        self.chart_pairs: set[tuple[str, str]] = set()
        self.indicator_pairs: set[tuple[str, str]] = set()
        self.quotes: dict[str, dict[str, object]] = {}
        self.candles: dict[tuple[str, str], CandleBuffer] = {}
        self.candle_times: dict[tuple[str, str], float] = {}
        self.specs: dict[str, dict[str, object]] = {}
        self.positions: list[dict[str, object]] = []
        self.pending_orders: list[dict[str, object]] = []
        self.algos: list[dict[str, object]] = []
        self.account: dict[str, object] = {}
        self.balance: dict[str, object] = {}
        self.leverages: dict[tuple[str, str], dict[str, object]] = {}
        self.account_error = "请先在「设置 → 服务器配置」填写服务地址与 Token"
        self.market_error = "行情连接中"
        self.closed = False
        self.started_at = time.time()
        self.generation = 0
        self.account_busy = False
        self.last_heartbeat = time.monotonic()
        self.last_account = 0.0
        self.last_candle_poll = 0.0
        self.last_spec_poll = 0.0
        self.last_derivative_poll = 0.0
        self.last_cloud_quote = 0.0
        self._cloud_quote_inflight = False

        self.transport = JsonTransport(self)
        self.ai_transport = AiStreamTransport(self)
        self.transport.set_proxy(dict(config))
        self.ai_transport.set_proxy(dict(config))
        self.ai_providers = ProviderManager(self.ai_transport, self.vault)
        self.backend = CloudBackendClient(self.transport)
        self._configure_backend()
        self.api = PublicMarketApi(self.transport, self.backend)

        self.market = MarketClient(Path(cache_dir), parent=self, source="okx", cloud_relay=self.backend)
        self.market.set_proxy(dict(config))
        self.market.price_ready.connect(self._price)
        self.chart_feed = ChartFeed(self)
        self.derivatives = DerivativeMonitor(self)
        self.cloud_indicator_ids: set[str] = set()

        self.scope: str = f"{self.environment}:cloud"
        self.ai_chat: AiChatService | None = None
        self.ai_chat_error = ""
        chat_store: AiChatStore | None = None
        try:
            chat_store = AiChatStore.from_main_path(self.store.path)
            self.ai_chat = AiChatService(
                chat_store,
                self.ai_providers,
                self.scope,
                self.chat_provider,
                build_registry(self),
                self,
                permission_mode_provider=lambda: self.ai_permission_mode,
            )
        except (ValueError, OSError, sqlite3.Error):
            if chat_store is not None:
                chat_store.close()
            self.ai_chat_error = "聊天数据库无法打开，行情与交易仍可使用；请检查本地聊天数据"

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._tick)
        if autostart:
            self.start()

    @property
    def account_connected(self) -> bool:
        return self.backend.configured

    @property
    def environment_label(self) -> str:
        return "实盘" if self.environment == "live" else "模拟盘"

    @property
    def needs_background_monitoring(self) -> bool:
        return self.backend.configured

    def start(self) -> None:
        if self.running or self.closed:
            return
        self.running = True
        self.last_heartbeat = time.monotonic()
        self.chart_feed.activate()
        self.timer.start()
        self.refresh_market()
        self._tick()
        if self.backend.configured:
            self.sync_risk_from_cloud()
            self.sync_indicators_from_cloud()

    def _instruments(self, rows: list[object] | None, error: ApiError | None) -> None:
        if self.closed:
            return
        if error:
            self.market_error = str(error)
        elif rows:
            self.specs = {
                str(row["instId"]): dict(row)
                for row in rows
                if isinstance(row, Mapping) and row.get("settleCcy") == "USDT" and row.get("ctType") == "linear"
            }
        self.updated.emit("market")

    def instruments(self) -> list[str]:
        raw_watch = self.settings.get("watchlist")
        result: set[str] = set(raw_watch) if isinstance(raw_watch, list) else set()
        result.add(self.selected)
        for i in range(1, 4):
            raw = self.config.get(f"symbol{i}")
            if isinstance(raw, str) and raw.strip():
                try:
                    result.add(instrument_id(raw))
                except ValueError:
                    pass
        result.update(pair[0] for pair in self.chart_pairs)
        result.update(str(p["instId"]) for p in self.positions if p.get("instId") and number(p.get("pos") or "0"))
        result.update(str(o["instId"]) for o in self.pending_orders if o.get("instId"))
        return sorted(result)

    def refresh_market(self) -> None:
        if self.backend.configured:
            self.market.refresh_prices([])
            self._refresh_cloud_quotes()
            return
        self.market.refresh_prices([inst.replace("-USDT-SWAP", "USDT") for inst in self.instruments()])

    def _refresh_cloud_quotes(self) -> None:
        if self.closed or self._cloud_quote_inflight or not self.backend.configured:
            return
        self._cloud_quote_inflight = True
        self.last_cloud_quote = time.time()
        generation = self.generation

        def done(rows: list[object] | None, error: ApiError | None) -> None:
            self._cloud_quote_inflight = False
            if self.closed or generation != self.generation or not self.backend.configured:
                return
            if error or not isinstance(rows, list):
                self.market_error = f"云端行情暂不可用：{error}" if error else "云端行情返回空数据"
                self.updated.emit("status")
                return
            wanted = set(self.instruments())
            now = time.time()
            updated_any = False
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                inst = row.get("instId")
                if not isinstance(inst, str) or inst not in wanted:
                    continue
                try:
                    price = float(str(row["last"]))
                    server_time = int(str(row["ts"])) / 1000
                except (KeyError, TypeError, ValueError):
                    continue
                if price <= 0 or not math.isfinite(price) or not -5 <= now - server_time <= 30:
                    continue
                previous = self.quotes.get(inst, {})
                prev_time = float(str(previous.get("time") or 0))
                if server_time < prev_time:
                    continue
                self.quotes[inst] = {
                    "instrument": inst,
                    "price": str(price),
                    "source": "cloud",
                    "time": server_time,
                    "received_at": now,
                }
                self.market_error = ""
                updated_any = True
            if updated_any:
                self.updated.emit("price")

        self.api.get("/api/v5/market/tickers", done, {"instType": "SWAP"})

    def _price(self, symbol: str, price: object, error: str, source: str) -> None:
        if self.closed or self.backend.configured:
            return
        inst = instrument_id(symbol)
        server_time = self.market.exchange_times.get(symbol)
        if (
            error
            or source != "okx"
            or server_time is None
            or not math.isfinite(server_time)
            or not -5 <= time.time() - server_time <= 30
        ):
            self.market_error = f"{inst} 行情不可用"
            self.quotes.pop(inst, None)
        else:
            now = time.time()
            previous = self.quotes.get(inst, {})
            if server_time < float(str(previous.get("time") or 0)):
                return
            self.quotes[inst] = {
                "instrument": inst,
                "price": str(price),
                "source": "okx",
                "time": server_time,
                "received_at": now,
            }
            self.market_error = ""
        self.updated.emit("price")

    def _tick(self) -> None:
        if self.closed:
            return
        mono, now = time.monotonic(), time.time()
        if mono - self.last_heartbeat > 30:
            self.quotes.clear()
            self.account["time"] = 0
            self.candle_times.clear()
            self.market_error = "监控存在休眠或暂停缺口，正在重新同步"
            self.chart_feed.reset()
            self.chart_feed.activate()
            self.last_candle_poll = 0.0
        self.last_heartbeat = mono
        if now - self.last_spec_poll >= (300 if self.specs else 30):
            self.last_spec_poll = now
            self.api.get("/api/v5/public/instruments", self._instruments, {"instType": "SWAP"})
        if now - self.last_derivative_poll >= 60:
            self.last_derivative_poll = now
            wanted = {self.selected} | {inst for inst, _ in self.chart_pairs}
            self.derivatives.schedule(wanted)
        if now - self.last_account >= 8:
            self.last_account = now
            self.refresh_account()
            self.refresh_market()
        elif self.backend.configured and now - self.last_cloud_quote >= 3:
            self._refresh_cloud_quotes()
        if now - self.last_candle_poll >= (20 if self.chart_feed.stream_state in ("实时", "云端实时") else 5):
            self.last_candle_poll = now
            pairs = {(self.selected, self.bar)} | self.chart_pairs | self.indicator_pairs
            for i, (inst, bar) in enumerate(sorted(pairs)):
                QTimer.singleShot(i * 350, lambda a=inst, b=bar: self.fetch_candles(a, b))
        self.updated.emit("status")

    def fetch_candles(self, inst: str, bar: str) -> None:
        self.chart_feed.fetch(inst, bar)

    def select(self, inst: str, bar: str | None = None) -> None:
        self.selected = instrument_id(inst)
        if bar:
            if bar not in BARS:
                raise ValueError("无效的图表周期")
            self.bar = bar
        if self.running:
            self.chart_feed.activate()
        self.refresh_market()
        self.fetch_candles(self.selected, self.bar)
        self.updated.emit("selection")

    def set_chart_pairs(self, pairs: set[tuple[str, str]]) -> None:
        self.chart_pairs = {(instrument_id(inst), bar) for inst, bar in pairs if bar in BARS}
        if self.running:
            self.chart_feed.activate()
            for pair in self.chart_pairs:
                self.fetch_candles(*pair)
            self.refresh_market()

    def set_indicator_pairs(self, pairs: set[tuple[str, str]]) -> None:
        normalized = {(instrument_id(inst), bar) for inst, bar in pairs if bar in BARS}
        if normalized == self.indicator_pairs:
            return
        self.indicator_pairs = normalized
        if self.running:
            self.chart_feed.activate()
            for pair in normalized:
                self.fetch_candles(*pair)

    def save_watchlist(self, values: list[str]) -> None:
        self.settings["watchlist"] = list(dict.fromkeys(instrument_id(v) for v in values if v.strip()))
        self.save_settings()
        self.refresh_market()

    def save_settings(self) -> None:
        self.store.put("settings", "workbench", self.settings)
        self.updated.emit("settings")

    def backend_settings(self) -> dict[str, object]:
        raw = self.settings.get("backend")
        if isinstance(raw, dict):
            url = str(raw.get("url") or DEFAULT_BACKEND_URL).strip() or DEFAULT_BACKEND_URL
            enabled = bool(raw.get("enabled", False))
            return {"enabled": enabled, "url": url}
        return {"enabled": False, "url": DEFAULT_BACKEND_URL}

    def _read_backend_token(self) -> str:
        try:
            record = self.vault.read("backend/api")
        except OSError:
            return ""
        if isinstance(record, dict):
            return str(record.get("token") or "").strip()
        return ""

    def has_backend_token(self) -> bool:
        return bool(self._read_backend_token())

    def _configure_backend(self) -> None:
        cfg = self.backend_settings()
        enabled = bool(cfg["enabled"])
        try:
            self.backend.configure(
                enabled=enabled,
                base_url=str(cfg["url"]),
                token=self._read_backend_token() if enabled else "",
            )
        except ValueError:
            self.backend.configure(enabled=False, base_url=DEFAULT_BACKEND_URL, token="")

    def save_backend(self, *, enabled: bool, url: str, token: str = "", clear_token: bool = False) -> None:
        normalized_url = normalize_backend_url(url)
        existing = self._read_backend_token()
        if clear_token:
            delete_fn = getattr(self.vault, "delete", None)
            if not callable(delete_fn):
                raise OSError("当前凭据存储不支持删除操作")
            delete_fn("backend/api")
            final_token = ""
        elif token.strip():
            write_fn = getattr(self.vault, "write", None)
            if not callable(write_fn):
                raise OSError("当前凭据存储不支持写入操作")
            final_token = token.strip()
            write_fn("backend/api", {"token": final_token})
        else:
            final_token = existing
        if enabled and not final_token:
            raise ValueError("启用云端量化后端前请先填写 API Token")
        self.settings["backend"] = {"enabled": bool(enabled), "url": normalized_url}
        self.backend.configure(enabled=bool(enabled), base_url=normalized_url, token=final_token)
        self.save_settings()
        self.updated.emit("backend")
        if self.running:
            self.chart_feed.reset()
            self.chart_feed.activate()
            self.last_spec_poll = 0.0
            self.last_candle_poll = 0.0
            self.refresh_market()
            self.refresh_account()
            if self.backend.configured:
                self.sync_risk_from_cloud()
                self.sync_indicators_from_cloud()

    def refresh_account(self) -> None:
        if self.closed or self.account_busy:
            return
        if not self.backend.configured:
            self.account_error = "请先在「设置 → 服务器配置」填写服务地址与 Token"
            self.account = {}
            self.balance = {}
            self.positions = []
            self.pending_orders = []
            self.algos = []
            self.updated.emit("account")
            return
        self.account_busy = True
        generation = self.generation
        env = self.environment

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            self.account_busy = False
            if self.closed or generation != self.generation:
                return
            if error or result is None:
                self.account_error = str(error) if error else "获取云端账户快照失败"
                self.account["time"] = 0
                self.updated.emit("account")
                return
            err_text = str(result.get("error") or "")
            if err_text:
                self.account_error = err_text
                self.account["time"] = 0
                self.updated.emit("account")
                return
            raw_acct = result.get("account")
            raw_bal = result.get("balance")
            raw_pos = result.get("positions")
            raw_orders = result.get("pending_orders")
            raw_algos = result.get("algos")
            self.account = dict(raw_acct) if isinstance(raw_acct, Mapping) else {}
            if "time" not in self.account:
                snap_time = result.get("time", result.get("ts"))
                if isinstance(snap_time, (int, float)) and not isinstance(snap_time, bool):
                    self.account["time"] = float(snap_time)
            self.balance = dict(raw_bal) if isinstance(raw_bal, Mapping) else {}
            self._record_local_equity(self.balance)
            self.positions = [
                dict(p) for p in raw_pos
                if isinstance(p, Mapping) and str(p.get("instId", "")).endswith("-USDT-SWAP") and number(p.get("pos") or "0")
            ] if isinstance(raw_pos, list) else []
            self.pending_orders = [
                dict(o) for o in raw_orders
                if isinstance(o, Mapping) and str(o.get("instId", "")).endswith("-USDT-SWAP")
            ] if isinstance(raw_orders, list) else []
            self.algos = [
                dict(a) for a in raw_algos
                if isinstance(a, Mapping) and str(a.get("instId", "")).endswith("-USDT-SWAP")
            ] if isinstance(raw_algos, list) else []
            self.account_error = ""
            self.updated.emit("account")

        self.backend.execution_account(env, done)

    def _record_local_equity(self, balance: Mapping[str, object]) -> None:
        total_eq, avail_eq, upl = account_balance_metrics(balance)
        if total_eq is None:
            return
        now_s = time.time()
        bucket = int(now_s // 60) * 60
        self.store.put(
            "account_equity",
            f"{bucket:013d}",
            {
                "time": int(now_s * 1000),
                "equity": str(total_eq),
                "avail_eq": str(avail_eq) if avail_eq is not None else "",
                "upl": str(upl) if upl is not None else "",
            },
            self.scope,
        )

    def local_equity_points(self, env: Literal["demo", "live"] | None = None, *, days: int = 30) -> list[dict[str, object]]:
        target_scope = f"{env}:cloud" if env is not None else self.scope
        cutoff_ms = int((time.time() - max(1, days) * 86400) * 1000)
        rows: list[dict[str, object]] = []
        for _, row in self.store.list("account_equity", target_scope):
            try:
                ts_ms = int(str(row.get("time") or 0))
                eq = str(row.get("equity") or "")
                if ts_ms >= cutoff_ms and eq:
                    rows.append({"time": ts_ms, "equity": eq, "source": "local"})
            except (ValueError, TypeError):
                continue
        rows.sort(key=lambda item: int(str(item["time"])))
        return rows

    def change_account(self, environment: str) -> None:
        if environment not in ("demo", "live"):
            raise ValueError("仅支持 demo（云端模拟盘）与 live（云端实盘）")
        typed_env: Literal["demo", "live"] = "live" if environment == "live" else "demo"
        if self.ai_chat is not None:
            self.ai_chat.scope_changing()
        self.generation += 1
        self.chart_feed.reset()
        self.derivatives.reset()
        self.last_derivative_poll = 0.0
        self.candle_times.clear()
        self.transport.cancel_all()
        self.ai_transport.cancel_all()
        self.environment = typed_env
        self.settings["environment"] = typed_env
        self.scope = f"{typed_env}:cloud"
        self.positions, self.pending_orders, self.algos = [], [], []
        self.account, self.balance, self.leverages = {}, {}, {}
        self.account_busy = False
        self.account_error = "正在连接云端账户…" if self.backend.configured else "请先在「设置 → 云端后端」配置服务地址与 Token"
        if self.ai_chat is not None:
            self.ai_chat.set_scope(self.scope)
        self.save_settings()
        self.refresh_account()
        if self.backend.configured:
            self.sync_risk_from_cloud(typed_env)
        self.updated.emit("environment")
        if self.running:
            self.chart_feed.activate()
            self.fetch_candles(self.selected, self.bar)

    def set_proxy(self, config: Mapping[str, object]) -> None:
        if {k: v for k, v in config.items() if k.startswith("proxy_")} == {
            k: v for k, v in self.config.items() if k.startswith("proxy_")
        }:
            return
        self.config = dict(config)
        if self.ai_chat is not None:
            self.ai_chat.cancel()
        self.transport.set_proxy(dict(config))
        self.ai_transport.set_proxy(dict(config))
        self.market.set_proxy(dict(config))
        self.chart_feed.reset()
        self.derivatives.reset()
        self.last_derivative_poll = 0.0
        self.candle_times.clear()
        if self.running:
            self.chart_feed.activate()
        self.quotes.clear()
        self.account["time"] = 0
        if self.running:
            self.refresh_market()
        self.updated.emit("proxy")

    # ------------------------------------------------------------------
    # 全局急停、AI 三档权限、可配置风控策略与审计日志
    # ------------------------------------------------------------------

    @property
    def kill_switch_active(self) -> bool:
        return bool(self.settings.get("kill_switch_active", False))

    def sync_risk_from_cloud(self, env: str | None = None) -> None:
        """以云端风控与急停状态为权威源，拉取并刷新本地缓存。"""
        if self.closed or not self.backend.configured:
            return
        target: Literal["demo", "live"] = "live" if (env or self.environment) == "live" else "demo"

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if self.closed or error or not isinstance(result, Mapping):
                return
            raw_policy = result.get("policy")
            if not isinstance(raw_policy, Mapping):
                return
            try:
                policy = RiskPolicy.from_mapping(raw_policy)
            except ValueError:
                return
            new_dict = policy.to_dict()
            prev = self.store.get("risk_policy", target)
            changed = prev != new_dict
            if changed:
                self.store.put("risk_policy", target, new_dict)
            if target == self.environment:
                prev_ks = bool(self.settings.get("kill_switch_active", False))
                prev_reason = str(self.settings.get("kill_switch_reason") or "")
                if prev_ks != policy.kill_switch or prev_reason != policy.kill_switch_reason:
                    self.settings["kill_switch_active"] = policy.kill_switch
                    self.settings["kill_switch_reason"] = policy.kill_switch_reason
                    self.store.put("settings", "workbench", self.settings)
                    changed = True
            if changed:
                self.updated.emit("environment")
                self.updated.emit("risk")

        self.backend.get_execution_risk(target, done)

    def sync_indicators_from_cloud(self) -> None:
        """从云端同步自定义脚本指标至本地目录（供图表与云端回测共用）。"""
        if self.closed or not self.backend.configured:
            return

        def done(items: list[dict[str, object]] | None, error: ApiError | None) -> None:
            if self.closed or error or items is None:
                return
            synced_ids: set[str] = set()
            changed = False
            for row in items:
                identity = row.get("id")
                revision = row.get("revision")
                if (
                    isinstance(identity, str)
                    and identity.startswith("custom.")
                    and isinstance(revision, int)
                    and not isinstance(revision, bool)
                    and revision >= 1
                ):
                    key = f"{identity}/{revision}"
                    existing = self.store.get("indicator_definition", key)
                    if existing != row:
                        self.store.put("indicator_definition", key, dict(row))
                        changed = True
                    synced_ids.add(identity)
            self.cloud_indicator_ids = synced_ids
            if changed:
                self.indicator_library.load()
                self.updated.emit("indicator_definitions")

        self.backend.list_indicators(done)

    def push_indicator_to_cloud(self, program: object, source: str, language: str) -> None:
        """本地保存自定义指标后同步推送至云端，支持跨设备及云端回测/实盘执行。"""
        if self.closed or not self.backend.configured:
            return
        definition = getattr(program, "definition", None)
        identity = getattr(definition, "id", None)
        revision = getattr(definition, "revision", None)
        if not isinstance(identity, str) or not identity.startswith("custom.") or not isinstance(revision, int):
            return

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if self.closed:
                return
            if error or result is None:
                self.message.emit(f"自定义指标已本地保存，但同步云端失败：{error or '无响应'}")
                return
            self.cloud_indicator_ids.add(identity)

        self.backend.save_indicator(
            {
                "source": source,
                "language": language,
                "identity": identity,
                "revision_override": revision,
            },
            done,
        )

    def set_kill_switch(self, active: bool, reason: str = "", *, sync_cloud: bool = True) -> None:
        flag = bool(active)
        clean_reason = reason.strip()
        self.settings["kill_switch_active"] = flag
        self.settings["kill_switch_reason"] = clean_reason if flag else ""
        self.store.put("settings", "workbench", self.settings)
        env = self.environment
        raw_policy = self.store.get("risk_policy", env)
        policy_data = dict(raw_policy) if isinstance(raw_policy, Mapping) else {}
        policy_data["kill_switch"] = flag
        policy_data["kill_switch_reason"] = clean_reason if flag else ""
        self.store.put("risk_policy", env, policy_data)
        self.record_audit(
            "kill_switch",
            "全局一键急停已激活" if flag else "全局一键急停已解除",
            clean_reason or ("已阻断新开仓与 AI 自主执行" if flag else "已恢复正常交易与策略权限"),
            {"active": flag, "environment": env},
        )
        self.updated.emit("environment")
        self.updated.emit("risk")
        if sync_cloud and self.backend.configured:
            def _synced(_res: dict[str, object] | None, err: ApiError | None) -> None:
                if err and not self.closed:
                    self.message.emit(f"本地急停已生效，但同步云端失败：{err}")

            self.backend.trigger_kill_switch(env, flag, clean_reason, False, _synced)

    @property
    def ai_permission_mode(self) -> AiPermissionMode:
        modes = self.settings.get("ai_permission_modes")
        if isinstance(modes, Mapping):
            raw = modes.get(self.environment)
            if raw == "copilot":
                return "copilot"
            if raw == "autonomous":
                return "autonomous"
        return "plan"

    def set_ai_permission_mode(self, mode: AiPermissionMode) -> None:
        if mode not in ("plan", "copilot", "autonomous"):
            raise ValueError(f"不支持的 AI 权限模式：{mode}")
        raw_modes = self.settings.get("ai_permission_modes")
        modes: dict[str, str] = dict(raw_modes) if isinstance(raw_modes, Mapping) else {}
        modes[self.environment] = mode
        self.settings["ai_permission_modes"] = modes
        self.store.put("settings", "workbench", self.settings)
        self.record_audit(
            "ai_permission_changed",
            "AI 权限模式已切换",
            f"环境 {self.environment} → {mode}",
            {"environment": self.environment, "mode": mode},
        )
        self.updated.emit("ai_settings")

    def risk_policy(self, env: str | None = None) -> RiskPolicy:
        target = env or self.environment
        raw = self.store.get("risk_policy", target)
        data = dict(raw) if isinstance(raw, Mapping) else {}
        if target == self.environment and self.kill_switch_active:
            data["kill_switch"] = True
            data["kill_switch_reason"] = str(self.settings.get("kill_switch_reason") or "")
        return RiskPolicy.from_mapping(data)

    def save_risk_policy(self, raw: Mapping[str, object], env: str | None = None, *, sync_cloud: bool = True) -> RiskPolicy:
        target: Literal["demo", "live"] = "live" if (env or self.environment) == "live" else "demo"
        policy = RiskPolicy.from_mapping(raw)
        self.store.put("risk_policy", target, policy.to_dict())
        if target == self.environment:
            self.settings["kill_switch_active"] = policy.kill_switch
            self.settings["kill_switch_reason"] = policy.kill_switch_reason
            self.store.put("settings", "workbench", self.settings)
            self.updated.emit("environment")
        self.record_audit(
            "risk_policy_updated",
            "风控策略已更新",
            f"环境 {target} · 止损要求={policy.require_stop_loss} · 急停={policy.kill_switch}",
            {"environment": target, "policy": policy.to_dict()},
        )
        self.updated.emit("risk")
        if sync_cloud and self.backend.configured:
            def _synced(_res: dict[str, object] | None, err: ApiError | None) -> None:
                if err and not self.closed:
                    self.message.emit(f"本地风控已保存，但同步云端失败：{err}")

            self.backend.update_execution_risk(target, policy.to_dict(), _synced)
        return policy

    def record_audit(
        self,
        event_type: str,
        title: str,
        message: str,
        data: Mapping[str, object] | None = None,
    ) -> str:
        entry: dict[str, object] = {
            "time": time.time(),
            "env": self.environment,
            "scope": self.scope,
            "type": event_type,
            "title": title,
            "message": message,
            "data": dict(data) if data is not None else {},
        }
        key = self.store.append("exec_audit", entry, self.scope)
        self.updated.emit("audit")
        return key

    def audit_logs(self, limit: int = 100) -> list[dict[str, object]]:
        rows = self.store.list("exec_audit", self.scope)
        items = [dict(body, id=key) for key, body in rows if isinstance(body, Mapping)]
        items.sort(key=lambda item: float(str(item.get("time") or 0)), reverse=True)
        return items[:max(1, limit)]

    def trading_allowed(self) -> bool:
        return not self.kill_switch_active and self.environment in ("demo", "live")

    # ------------------------------------------------------------------
    # 云端统一交易执行代理（全部发单均由云端服务器执行，客户端免代理）
    # ------------------------------------------------------------------

    def check_local_risk(
        self,
        draft: OrderDraft,
        *,
        source: ExecutionSource,
        leverage: Decimal | None = None,
    ) -> None:
        policy = self.risk_policy()
        now = time.time()
        spec = self.specs.get(draft.instrument, {})
        quote = self.quotes.get(draft.instrument)
        live_px = number(quote["price"], "行情价", positive=True) if quote and quote.get("price") else Decimal(0)
        unit = Decimal(1)
        if spec.get("ctVal"):
            unit = number(spec["ctVal"], positive=True) * number(spec.get("ctMult") or "1", positive=True)
        size_val = number(draft.size, "合约张数", positive=True)
        notional = size_val * unit * live_px if live_px > 0 else Decimal("0.01")
        equity = number(self.balance["totalEq"], "权益") if self.balance.get("totalEq") not in (None, "") else Decimal(0)
        daily_pnl = number(self.balance["upl"], "当日盈亏") if self.balance.get("upl") not in (None, "") else Decimal(0)
        total_notional = Decimal(0)
        for pos in self.positions:
            raw_n = pos.get("notionalUsd")
            if raw_n not in (None, ""):
                total_notional += abs(number(raw_n, "名义敞口"))
        quote_age = (now - float(str(quote["time"]))) if quote and quote.get("time") is not None else 999.0
        acct_age = now - float(str(self.account.get("time") or 0))
        decision = evaluate_risk(
            policy,
            RiskOrderContext(
                instrument=draft.instrument,
                is_reduce_only=draft.action == "close",
                notional_usdt=notional if notional > 0 else Decimal("0.01"),
                has_stop_loss=bool(draft.stop_loss),
                leverage=leverage,
            ),
            RiskAccountSnapshot(
                equity_usdt=equity,
                daily_pnl_usdt=daily_pnl,
                total_notional_usdt=total_notional,
                quote_age_seconds=quote_age,
                account_age_seconds=acct_age,
            ),
            source=source,
        )
        if not decision.allowed:
            self.record_audit("risk_rejected", f"下单被本地风控拦截：{draft.instrument}", f"[{decision.code}] {decision.reason}")
            raise ValueError(f"风控拦截（{decision.code}）：{decision.reason}")

    def submit_order(
        self,
        draft: OrderDraft,
        *,
        source: ExecutionSource = "manual",
        reason: str = "",
        leverage: str | None = None,
        callback: ExecCallback | None = None,
    ) -> str | None:
        if not self.backend.configured:
            raise ValueError("请先在「设置 → 云端后端」配置服务地址与 Token")
        if self.kill_switch_active:
            raise ValueError("全局一键急停已激活，禁止提交订单")
        lev_val = number(leverage, "杠杆倍数", positive=True) if leverage else None
        if source != "emergency":
            self.check_local_risk(draft, source=source, leverage=lev_val)
        body: dict[str, object] = {
            "instrument": instrument_id(draft.instrument),
            "action": draft.action,
            "direction": draft.direction,
            "order_type": draft.order_type if draft.order_type in ("market", "limit") else "market",
            "size": draft.size,
            "price": draft.price,
            "margin": draft.margin,
            "stop_loss": draft.stop_loss,
            "take_profit": draft.take_profit,
            "reason": reason or draft.reason,
            "leverage": leverage,
            "source": source,
        }
        env = self.environment

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if not error and result is not None:
                self.record_audit(
                    "cloud_order_submitted",
                    f"云端下单：{body['instrument']}",
                    f"来源={source} · {draft.action}/{draft.direction} {draft.size} 张",
                    {"env": env, "result": result.get("order")},
                )
                self.refresh_account()
                self.updated.emit("orders")
            if callback is not None:
                callback(result, error)

        return self.backend.submit_execution_order(env, body, done)

    def cancel_order(
        self,
        inst_id: str,
        order_id: str,
        *,
        source: ExecutionSource = "manual",
        callback: ExecCallback | None = None,
    ) -> str | None:
        if not self.backend.configured:
            raise ValueError("请先在「设置 → 云端后端」配置服务地址与 Token")
        if self.kill_switch_active and source != "emergency":
            raise ValueError("全局一键急停已激活，禁止撤单")
        env = self.environment

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if not error:
                self.refresh_account()
                self.updated.emit("orders")
            if callback is not None:
                callback(result, error)

        return self.backend.cancel_execution_order(env, instrument_id(inst_id), order_id, source, done)

    def set_leverage(
        self,
        inst_id: str,
        leverage: str,
        margin_mode: Literal["cross", "isolated"] = "cross",
        *,
        source: ExecutionSource = "manual",
        callback: ExecCallback | None = None,
    ) -> str | None:
        if not self.backend.configured:
            raise ValueError("请先在「设置 → 云端后端」配置服务地址与 Token")
        if self.kill_switch_active:
            raise ValueError("全局一键急停已激活，禁止调整杠杆")
        env = self.environment

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if not error:
                self.leverages.clear()
                self.refresh_account()
            if callback is not None:
                callback(result, error)

        return self.backend.set_execution_leverage(env, instrument_id(inst_id), leverage, margin_mode, source, done)

    def place_algo_order(
        self,
        payload: Mapping[str, object],
        *,
        source: ExecutionSource = "manual",
        callback: ExecCallback | None = None,
    ) -> str | None:
        if not self.backend.configured:
            raise ValueError("请先在「设置 → 云端后端」配置服务地址与 Token")
        if self.kill_switch_active and source != "emergency":
            raise ValueError("全局一键急停已激活，禁止设置止盈止损")
        env = self.environment

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if not error:
                self.refresh_account()
                self.updated.emit("orders")
            if callback is not None:
                callback(result, error)

        return self.backend.place_execution_algo(env, payload, source, done)

    def cancel_algo_orders(
        self,
        items: list[dict[str, object]],
        *,
        source: ExecutionSource = "manual",
        callback: ExecCallback | None = None,
    ) -> str | None:
        if not self.backend.configured:
            raise ValueError("请先在「设置 → 云端后端」配置服务地址与 Token")
        if self.kill_switch_active and source != "emergency":
            raise ValueError("全局一键急停已激活，禁止撤销止盈止损")
        env = self.environment

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if not error:
                self.refresh_account()
                self.updated.emit("orders")
            if callback is not None:
                callback(result, error)

        return self.backend.cancel_execution_algos(env, items, source, done)

    def sync_history(
        self,
        begin_ms: int,
        end_ms: int,
        callback: ExecCallback | None = None,
    ) -> str | None:
        if not self.backend.configured:
            raise ValueError("请先在「设置 → 云端后端」配置服务地址与 Token")
        scope = self.scope
        env = self.environment

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if not error and result is not None:
                fills = result.get("fills")
                orders = result.get("orders")
                bills = result.get("bills")
                if isinstance(fills, list):
                    for row in fills:
                        if isinstance(row, Mapping):
                            key = str(row.get("billId") or row.get("tradeId") or row.get("ordId") or "")
                            if key:
                                self.store.put("fills", key, dict(row), scope)
                if isinstance(orders, list):
                    for row in orders:
                        if isinstance(row, Mapping) and row.get("ordId"):
                            self.store.put("orders", str(row["ordId"]), dict(row), scope)
                if isinstance(bills, list):
                    for row in bills:
                        if isinstance(row, Mapping) and row.get("billId"):
                            self.store.put("bills", str(row["billId"]), dict(row), scope)
                self.store.put("state", "history_cursor", end_ms / 1000, scope)
                self.updated.emit("history")
            if callback is not None:
                callback(result, error)

        return self.backend.execution_history(env, begin_ms, end_ms, done)

    def execute_copilot_proposal(self, proposal: Mapping[str, object]) -> dict[str, object]:
        """用户一键批准 Co-pilot 提案后统一路由至云端执行。"""
        kind = str(proposal.get("proposal_kind") or "order")
        if self.kill_switch_active:
            raise ValueError("全局一键急停已激活，禁止执行 Co-pilot 提案")
        if not self.backend.configured:
            raise ValueError("请先在「设置 → 云端后端」配置服务地址与 Token")
        if kind == "order":
            draft = OrderDraft.from_ai(proposal.get("draft"))
            if not draft.size:
                raise ValueError("提案缺少下单张数 size")
            raw_lev = proposal.get("leverage")
            lev_str = str(raw_lev).strip() if raw_lev not in (None, "") else None
            req_id = self.submit_order(
                draft,
                source="ai_copilot",
                reason=draft.reason,
                leverage=lev_str,
            )
            self.record_audit(
                "copilot_order_executed",
                f"Co-pilot 提案已发往云端：{draft.instrument}",
                f"{draft.action} {draft.direction} {draft.size} 张",
                {"proposal_id": proposal.get("proposal_id", ""), "request_id": req_id},
            )
            return {"status": "submitted_to_cloud", "request_id": req_id or ""}
        if kind == "cancel_order":
            inst = instrument_id(str(proposal.get("instrument") or ""))
            ord_id = str(proposal.get("order_id") or "").strip()
            if not ord_id:
                raise ValueError("撤单提案缺少 order_id")
            self.cancel_order(inst, ord_id, source="ai_copilot")
            self.record_audit("copilot_cancel_executed", f"Co-pilot 提案已发往云端撤单：{inst}", f"ordId={ord_id}")
            return {"status": "submitted_to_cloud", "order_id": ord_id}
        if kind == "set_leverage":
            inst = instrument_id(str(proposal.get("instrument") or ""))
            lev_val = number(proposal.get("leverage"), "杠杆倍数", positive=True)
            policy = self.risk_policy()
            if policy.max_leverage is not None and lev_val > policy.max_leverage:
                raise ValueError(f"目标杠杆 {lev_val}x 超过风控上限 {policy.max_leverage}x")
            margin: Literal["cross", "isolated"] = "isolated" if proposal.get("margin") == "isolated" else "cross"
            self.set_leverage(inst, str(lev_val), margin, source="ai_copilot")
            self.record_audit("copilot_leverage_executed", f"Co-pilot 提案已发往云端调杠杆：{inst}", f"{margin} {lev_val}x")
            return {"status": "submitted_to_cloud", "leverage": str(lev_val)}
        raise ValueError(f"不支持的 Co-pilot 提案类型：{kind}")

    def context(self, inst: str | None = None) -> dict[str, object]:
        target = inst or self.selected
        fields = ("instId", "posSide", "pos", "availPos", "avgPx", "upl", "uplRatio", "lever", "mgnMode", "liqPx")
        return {
            "captured_at": time.time(),
            "environment": self.environment,
            "instrument": target,
            "market": deepcopy(self.quotes.get(target, {})),
            "bar": self.bar,
            "positions": [{key: p.get(key, "") for key in fields} for p in self.positions if p.get("instId") == target],
            "account_fresh": time.time() - float(str(self.account.get("time") or 0)) <= 20,
        }

    def chat_provider(self, provider_id: str) -> ProviderConfig | None:
        key = provider_id or str(self.settings.get("chat_service") or "")
        record = self.store.get("ai_service", key) if key else None
        if not key:
            records = self.store.list("ai_service", limit=1)
            record = records[0][1] if records else None
        if record is None:
            return None
        parsed = ProviderConfig.from_record(record)
        if key and parsed.id != key:
            raise ValueError("AI 服务记录标识不一致，请重新配置")
        return parsed

    def journal(self) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        trades, unassigned = aggregate(
            [r for _, r in self.store.list("fills", self.scope)],
            [r for _, r in self.store.list("bills", self.scope)],
            [r for _, r in self.store.list("orders", self.scope)],
        )
        for trade in trades:
            note = self.store.get("journal_note", trade["id"], {}, self.scope)
            trade["note"] = note
        return trades, unassigned

    def review_context(self, selected: list[str], begin: float, end: float) -> dict[str, object]:
        all_trades, unassigned = self.journal()
        wanted = set(selected)
        def _ts(value: object, default: float = 0.0) -> float:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
            if isinstance(value, (str, Decimal)):
                try:
                    return float(value)
                except ValueError:
                    return default
            return default

        now_ms = time.time() * 1000
        trades = (
            [row for row in all_trades if row["id"] in wanted]
            if wanted
            else [
                row
                for row in all_trades
                if _ts(row.get("start")) <= end * 1000 and (_ts(row.get("end")) or now_ms) >= begin * 1000
            ]
        )
        if not trades:
            raise ValueError("当前选择没有可复盘交易，请先从云端同步历史或调整范围")
        trade_ids = {row["id"] for row in trades}
        instruments = {row["instrument"] for row in trades}
        scoped_unassigned = [
            item
            for item in unassigned
            if item.get("trade") in trade_ids
            or (item.get("trade") is None and item.get("instrument") in instruments)
        ]
        return {
            "range": {"begin": begin, "end": end},
            "selection": "explicit" if wanted else "overlapping_range",
            "environment": self.environment,
            "trades": trades,
            "statistics": summarize(trades),
            "unassigned_costs": scoped_unassigned,
        }

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.ai_chat is not None:
            self.ai_chat.close()
        self.timer.stop()
        self.market.close()
        self.chart_feed.close()
        self.io.close()
        self.compute.close()
        if self._market_cache is not None:
            self._market_cache.close()
        self.derivatives.reset()
        self.transport.close()
        self.ai_transport.close()
        self.store.close()
