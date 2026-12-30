"""服务端配置加载与校验；所有敏感凭据仅从环境变量读取。"""
from dataclasses import dataclass
import os

from coinpilot_ai.market.intervals import BARS
from coinpilot_ai.trading.models import instrument_id

DEFAULT_WATCH_SYMBOLS: tuple[str, ...] = (
    "BTC-USDT-SWAP",
    "ETH-USDT-SWAP",
    "SOL-USDT-SWAP",
    "BNB-USDT-SWAP",
    "XRP-USDT-SWAP",
    "DOGE-USDT-SWAP",
    "ADA-USDT-SWAP",
    "AVAX-USDT-SWAP",
    "LINK-USDT-SWAP",
    "SUI-USDT-SWAP",
    "BCH-USDT-SWAP",
    "LTC-USDT-SWAP",
    "UNI-USDT-SWAP",
    "AAVE-USDT-SWAP",
    "DOT-USDT-SWAP",
    "NEAR-USDT-SWAP",
    "APT-USDT-SWAP",
    "ARB-USDT-SWAP",
    "OP-USDT-SWAP",
    "TRX-USDT-SWAP",
)

DEFAULT_SYNC_BARS: tuple[str, ...] = ("5m", "15m", "1H", "4H", "1D")
DEFAULT_SPOT_BARS: tuple[str, ...] = ("15m", "1H", "4H", "1D")
DEFAULT_SIGNAL_CHANNELS: tuple[str, ...] = ("heyue151",)


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_int(raw: str | None, default: int, *, minimum: int = 1) -> int:
    if raw is None or not raw.strip():
        return default
    value = int(raw.strip())
    if value < minimum:
        raise ValueError(f"配置项须不小于 {minimum}")
    return value


def _parse_symbols(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return DEFAULT_WATCH_SYMBOLS
    result: list[str] = []
    for item in raw.replace("，", ",").split(","):
        cleaned = item.strip()
        if cleaned:
            sym = instrument_id(cleaned)
            if sym not in result:
                result.append(sym)
    return tuple(result) or DEFAULT_WATCH_SYMBOLS


def _parse_bars(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return default
    result: list[str] = []
    for item in raw.replace("，", ",").split(","):
        bar = item.strip()
        if not bar:
            continue
        if bar not in BARS:
            raise ValueError(f"不支持的同步周期：{bar}")
        if bar not in result:
            result.append(bar)
    return tuple(result) or default


def _parse_signal_channels(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_SIGNAL_CHANNELS
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in ("none", "off", "false"):
        return ()
    result: list[str] = []
    for item in cleaned.replace("，", ",").split(","):
        tok = item.strip()
        if tok and tok not in result:
            result.append(tok)
    return tuple(result)


@dataclass(frozen=True)
class OkxCredentials:
    api_key: str = ""
    secret_key: str = ""
    passphrase: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.secret_key and self.passphrase)


@dataclass(frozen=True)
class ServerConfig:
    database_url: str
    api_token: str
    okx_base_url: str = "https://www.okx.com"
    default_symbols: tuple[str, ...] = DEFAULT_WATCH_SYMBOLS
    sync_bars: tuple[str, ...] = DEFAULT_SYNC_BARS
    spot_bars: tuple[str, ...] = DEFAULT_SPOT_BARS
    backfill_days_long: int = 1095
    backfill_days_hour: int = 180
    backfill_days_minute: int = 60
    backfill_days_5m: int = 30
    sync_interval_seconds: int = 300
    orderbook_interval_seconds: int = 60
    sync_enabled: bool = True
    derivatives_enabled: bool = True
    spot_enabled: bool = True
    orderbook_enabled: bool = True
    execution_enabled: bool = True
    execution_poll_seconds: int = 15
    signal_follow_enabled: bool = True
    signal_poll_seconds: int = 10
    default_signal_channels: tuple[str, ...] = DEFAULT_SIGNAL_CHANNELS
    okx_demo_credentials: OkxCredentials = OkxCredentials()
    okx_live_credentials: OkxCredentials = OkxCredentials()
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    def credentials_for(self, env: str) -> OkxCredentials:
        if env == "demo":
            return self.okx_demo_credentials
        if env == "live":
            return self.okx_live_credentials
        raise ValueError(f"不支持的交易环境：{env}")

    def backfill_days_for(self, bar: str) -> int:
        seconds = BARS[bar]
        if seconds >= 14400:
            return self.backfill_days_long
        if seconds >= 3600:
            return self.backfill_days_hour
        if seconds <= 300:
            return self.backfill_days_5m
        return self.backfill_days_minute

    @classmethod
    def from_env(cls) -> "ServerConfig":
        database_url = os.environ.get("DATABASE_URL", "").strip()
        if not database_url:
            raise ValueError("必须设置环境变量 DATABASE_URL")
        api_token = os.environ.get("COINPILOT_API_TOKEN", "").strip()
        if len(api_token) < 16:
            raise ValueError("必须设置长度至少 16 位的环境变量 COINPILOT_API_TOKEN")
        return cls(
            database_url=database_url,
            api_token=api_token,
            okx_base_url=os.environ.get("OKX_BASE_URL", "https://www.okx.com").strip().rstrip("/"),
            default_symbols=_parse_symbols(os.environ.get("COINPILOT_DEFAULT_SYMBOLS")),
            sync_bars=_parse_bars(os.environ.get("COINPILOT_SYNC_BARS"), DEFAULT_SYNC_BARS),
            spot_bars=_parse_bars(os.environ.get("COINPILOT_SPOT_BARS"), DEFAULT_SPOT_BARS),
            backfill_days_long=_parse_int(os.environ.get("COINPILOT_BACKFILL_DAYS_LONG"), 1095, minimum=7),
            backfill_days_hour=_parse_int(os.environ.get("COINPILOT_BACKFILL_DAYS_HOUR"), 180, minimum=3),
            backfill_days_minute=_parse_int(os.environ.get("COINPILOT_BACKFILL_DAYS_MINUTE"), 60, minimum=1),
            backfill_days_5m=_parse_int(os.environ.get("COINPILOT_BACKFILL_DAYS_5M"), 30, minimum=1),
            sync_interval_seconds=_parse_int(os.environ.get("COINPILOT_SYNC_INTERVAL_SECONDS"), 300, minimum=30),
            orderbook_interval_seconds=_parse_int(os.environ.get("COINPILOT_ORDERBOOK_INTERVAL_SECONDS"), 60, minimum=15),
            sync_enabled=_parse_bool(os.environ.get("COINPILOT_SYNC_ENABLED"), True),
            derivatives_enabled=_parse_bool(os.environ.get("COINPILOT_DERIVATIVES_ENABLED"), True),
            spot_enabled=_parse_bool(os.environ.get("COINPILOT_SPOT_ENABLED"), True),
            orderbook_enabled=_parse_bool(os.environ.get("COINPILOT_ORDERBOOK_ENABLED"), True),
            execution_enabled=_parse_bool(os.environ.get("COINPILOT_EXECUTION_ENABLED"), True),
            execution_poll_seconds=_parse_int(os.environ.get("COINPILOT_EXECUTION_POLL_SECONDS"), 15, minimum=3),
            signal_follow_enabled=_parse_bool(os.environ.get("COINPILOT_SIGNAL_FOLLOW_ENABLED"), True),
            signal_poll_seconds=_parse_int(os.environ.get("COINPILOT_SIGNAL_POLL_SECONDS"), 10, minimum=5),
            default_signal_channels=_parse_signal_channels(os.environ.get("COINPILOT_DEFAULT_SIGNAL_CHANNELS")),
            okx_demo_credentials=OkxCredentials(
                api_key=os.environ.get("OKX_DEMO_API_KEY", "").strip(),
                secret_key=os.environ.get("OKX_DEMO_SECRET_KEY", "").strip(),
                passphrase=os.environ.get("OKX_DEMO_PASSPHRASE", "").strip(),
            ),
            okx_live_credentials=OkxCredentials(
                api_key=os.environ.get("OKX_LIVE_API_KEY", "").strip(),
                secret_key=os.environ.get("OKX_LIVE_SECRET_KEY", "").strip(),
                passphrase=os.environ.get("OKX_LIVE_PASSPHRASE", "").strip(),
            ),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        )
