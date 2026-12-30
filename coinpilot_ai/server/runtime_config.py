"""服务端运行时配置与加密凭据持久化管理器。

允许桌面端通过鉴权 HTTPS API 热更新 OKX 模拟/实盘密钥、Telegram 推送及采集/执行功能开关，
无需每次登录服务器修改 .env。所有密钥在入库前使用基于 COINPILOT_API_TOKEN 派生的
Encrypt-then-MAC (SHA-256 CTR + HMAC-SHA256) 方案加密存储，查询接口永不回传明文。
"""
from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import secrets
from typing import Literal, TypedDict

from .config import OkxCredentials, ServerConfig
from .db import StorageProtocol

logger = logging.getLogger(__name__)

_SCOPE = "server_runtime"
_SECRET_KIND = "secret_override"
_FEATURE_KIND = "feature_override"
_FEATURE_KEY = "default"

SecretSource = Literal["runtime", "env", "none"]
Environment = Literal["demo", "live"]


class OkxCredentialSummary(TypedDict):
    configured: bool
    source: SecretSource
    api_key_hint: str
    has_secret: bool
    has_passphrase: bool


class TelegramConfigSummary(TypedDict):
    enabled: bool
    configured: bool
    source: SecretSource
    has_bot_token: bool
    chat_id_hint: str


class FeatureFlags(TypedDict):
    sync_enabled: bool
    derivatives_enabled: bool
    spot_enabled: bool
    orderbook_enabled: bool
    execution_enabled: bool
    sync_interval_seconds: int
    orderbook_interval_seconds: int
    execution_poll_seconds: int
    signal_follow_enabled: bool
    signal_poll_seconds: int


class RuntimeConfigView(TypedDict):
    okx: dict[Environment, OkxCredentialSummary]
    telegram: TelegramConfigSummary
    features: FeatureFlags
    watched_symbols: list[str]


@dataclass(frozen=True)
class TelegramSettings:
    enabled: bool = False
    bot_token: str = ""
    chat_id: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)


def mask_hint(value: str) -> str:
    clean = value.strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "****"
    return f"{clean[:4]}…{clean[-4:]}"


def _derive_keys(master_secret: str) -> tuple[bytes, bytes]:
    raw = master_secret.encode("utf-8")
    enc_key = hmac.new(raw, b"coinpilot:runtime:enc:v1", hashlib.sha256).digest()
    mac_key = hmac.new(raw, b"coinpilot:runtime:mac:v1", hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    chunks: list[bytes] = []
    counter = 0
    remaining = length
    while remaining > 0:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        chunks.append(block[:remaining])
        remaining -= len(block)
        counter += 1
    return b"".join(chunks)


def seal_json(payload: Mapping[str, object], master_secret: str) -> dict[str, object]:
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    enc_key, mac_key = _derive_keys(master_secret)
    nonce = secrets.token_bytes(16)
    stream = _keystream(enc_key, nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
    tag = hmac.new(mac_key, b"v1" + nonce + ciphertext, hashlib.sha256).digest()
    return {
        "v": 1,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ciphertext).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
    }


def open_json(envelope: Mapping[str, object], master_secret: str) -> dict[str, object] | None:
    if envelope.get("v") != 1:
        return None
    raw_nonce = envelope.get("nonce")
    raw_ct = envelope.get("ct")
    raw_tag = envelope.get("tag")
    if not (isinstance(raw_nonce, str) and isinstance(raw_ct, str) and isinstance(raw_tag, str)):
        return None
    try:
        nonce = base64.b64decode(raw_nonce.encode("ascii"))
        ciphertext = base64.b64decode(raw_ct.encode("ascii"))
        tag = base64.b64decode(raw_tag.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return None
    enc_key, mac_key = _derive_keys(master_secret)
    expected = hmac.new(mac_key, b"v1" + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        return None
    stream = _keystream(enc_key, nonce, len(ciphertext))
    plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream))
    try:
        decoded = json.loads(plaintext.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return dict(decoded) if isinstance(decoded, dict) else None


def _bounded_int(value: object, default: int, *, minimum: int, maximum: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{label} 须为整数")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 须为整数") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{label} 须在 {minimum}—{maximum} 之间")
    return parsed


class RuntimeConfigStore:
    """管理服务器运行时覆盖配置（加密凭据 + 功能开关），并与环境变量回退合并。"""

    def __init__(self, store: StorageProtocol, base_config: ServerConfig) -> None:
        self.store = store
        self.base = base_config

    def _read_secret(self, key: str) -> dict[str, object] | None:
        raw = self.store.get_record(_SECRET_KIND, key, _SCOPE)
        if raw is None:
            return None
        opened = open_json(raw, self.base.api_token)
        if opened is None:
            logger.warning("无法解密运行时凭据记录 %s（可能已更换 API Token），将回退环境变量", key)
        return opened

    def _write_secret(self, key: str, payload: Mapping[str, object]) -> None:
        sealed = seal_json(payload, self.base.api_token)
        self.store.put_record(_SECRET_KIND, key, sealed, _SCOPE)

    # ------------------------------------------------------------------
    # OKX 模拟盘 / 实盘凭据
    # ------------------------------------------------------------------

    def effective_okx(self, env: Environment) -> tuple[OkxCredentials, SecretSource]:
        env_creds = self.base.credentials_for(env)
        override = self._read_secret(f"okx_{env}")
        if override is not None:
            if override.get("cleared") is True:
                return OkxCredentials(), "none"
            creds = OkxCredentials(
                api_key=str(override.get("api_key") or "").strip(),
                secret_key=str(override.get("secret_key") or "").strip(),
                passphrase=str(override.get("passphrase") or "").strip(),
            )
            return creds, ("runtime" if creds.configured else "none")
        return env_creds, ("env" if env_creds.configured else "none")

    def update_okx(
        self,
        env: Environment,
        *,
        api_key: str | None = None,
        secret_key: str | None = None,
        passphrase: str | None = None,
        clear: bool = False,
    ) -> OkxCredentials:
        if clear:
            self._write_secret(f"okx_{env}", {"cleared": True})
            return OkxCredentials()
        current, _ = self.effective_okx(env)
        merged = OkxCredentials(
            api_key=(api_key.strip() if api_key is not None and api_key.strip() else current.api_key),
            secret_key=(secret_key.strip() if secret_key is not None and secret_key.strip() else current.secret_key),
            passphrase=(passphrase.strip() if passphrase is not None and passphrase.strip() else current.passphrase),
        )
        if not merged.configured:
            raise ValueError("OKX 密钥配置不完整，请补齐 API Key、Secret Key 和 Passphrase")
        self._write_secret(
            f"okx_{env}",
            {
                "cleared": False,
                "api_key": merged.api_key,
                "secret_key": merged.secret_key,
                "passphrase": merged.passphrase,
            },
        )
        return merged

    def summarize_okx(self, env: Environment) -> OkxCredentialSummary:
        creds, source = self.effective_okx(env)
        return {
            "configured": creds.configured,
            "source": source,
            "api_key_hint": mask_hint(creds.api_key),
            "has_secret": bool(creds.secret_key),
            "has_passphrase": bool(creds.passphrase),
        }

    # ------------------------------------------------------------------
    # Telegram 推送配置
    # ------------------------------------------------------------------

    def effective_telegram(self) -> tuple[TelegramSettings, SecretSource]:
        env_tok = self.base.telegram_bot_token.strip()
        env_cid = self.base.telegram_chat_id.strip()
        override = self._read_secret("telegram")
        if override is not None:
            if override.get("cleared") is True:
                return TelegramSettings(enabled=False, bot_token="", chat_id=""), "none"
            tok = str(override.get("bot_token") or "").strip()
            cid = str(override.get("chat_id") or "").strip()
            enabled = bool(override.get("enabled", True)) and bool(tok and cid)
            return TelegramSettings(enabled=enabled, bot_token=tok, chat_id=cid), (
                "runtime" if (tok and cid) else "none"
            )
        has_env = bool(env_tok and env_cid)
        return TelegramSettings(enabled=has_env, bot_token=env_tok, chat_id=env_cid), ("env" if has_env else "none")

    def update_telegram(
        self,
        *,
        enabled: bool | None = None,
        bot_token: str | None = None,
        chat_id: str | None = None,
        clear: bool = False,
    ) -> TelegramSettings:
        if clear:
            self._write_secret("telegram", {"cleared": True})
            return TelegramSettings(enabled=False, bot_token="", chat_id="")
        current, _ = self.effective_telegram()
        new_token = bot_token.strip() if (bot_token is not None and bot_token.strip()) else current.bot_token
        new_chat = chat_id.strip() if (chat_id is not None and chat_id.strip()) else current.chat_id
        new_enabled = current.enabled if enabled is None else bool(enabled)
        if new_enabled and not (new_token and new_chat):
            raise ValueError("启用 Telegram 告警前请同时配置 Bot Token 和 Chat ID")
        self._write_secret(
            "telegram",
            {
                "cleared": False,
                "enabled": new_enabled,
                "bot_token": new_token,
                "chat_id": new_chat,
            },
        )
        return TelegramSettings(enabled=new_enabled and bool(new_token and new_chat), bot_token=new_token, chat_id=new_chat)

    def summarize_telegram(self) -> TelegramConfigSummary:
        tg, source = self.effective_telegram()
        return {
            "enabled": tg.enabled,
            "configured": tg.configured,
            "source": source,
            "has_bot_token": bool(tg.bot_token),
            "chat_id_hint": mask_hint(tg.chat_id),
        }

    # ------------------------------------------------------------------
    # 运行时功能开关
    # ------------------------------------------------------------------

    def effective_features(self) -> FeatureFlags:
        raw = self.store.get_record(_FEATURE_KIND, _FEATURE_KEY, _SCOPE) or {}

        def flag(key: str, default: bool) -> bool:
            val = raw.get(key)
            return val if isinstance(val, bool) else default

        return {
            "sync_enabled": flag("sync_enabled", self.base.sync_enabled),
            "derivatives_enabled": flag("derivatives_enabled", self.base.derivatives_enabled),
            "spot_enabled": flag("spot_enabled", self.base.spot_enabled),
            "orderbook_enabled": flag("orderbook_enabled", self.base.orderbook_enabled),
            "execution_enabled": flag("execution_enabled", self.base.execution_enabled),
            "sync_interval_seconds": _bounded_int(
                raw.get("sync_interval_seconds"), self.base.sync_interval_seconds, minimum=30, maximum=3600, label="行情同步间隔"
            ),
            "orderbook_interval_seconds": _bounded_int(
                raw.get("orderbook_interval_seconds"),
                self.base.orderbook_interval_seconds,
                minimum=15,
                maximum=600,
                label="盘口快照间隔",
            ),
            "execution_poll_seconds": _bounded_int(
                raw.get("execution_poll_seconds"),
                self.base.execution_poll_seconds,
                minimum=5,
                maximum=300,
                label="执行轮询间隔",
            ),
            "signal_follow_enabled": flag("signal_follow_enabled", self.base.signal_follow_enabled),
            "signal_poll_seconds": _bounded_int(
                raw.get("signal_poll_seconds"),
                self.base.signal_poll_seconds,
                minimum=5,
                maximum=300,
                label="信号轮询间隔",
            ),
        }

    def update_features(self, patch: Mapping[str, object]) -> FeatureFlags:
        current = self.effective_features()
        merged: FeatureFlags = {
            "sync_enabled": bool(patch["sync_enabled"]) if "sync_enabled" in patch and patch["sync_enabled"] is not None else current["sync_enabled"],
            "derivatives_enabled": bool(patch["derivatives_enabled"]) if "derivatives_enabled" in patch and patch["derivatives_enabled"] is not None else current["derivatives_enabled"],
            "spot_enabled": bool(patch["spot_enabled"]) if "spot_enabled" in patch and patch["spot_enabled"] is not None else current["spot_enabled"],
            "orderbook_enabled": bool(patch["orderbook_enabled"]) if "orderbook_enabled" in patch and patch["orderbook_enabled"] is not None else current["orderbook_enabled"],
            "execution_enabled": bool(patch["execution_enabled"]) if "execution_enabled" in patch and patch["execution_enabled"] is not None else current["execution_enabled"],
            "sync_interval_seconds": _bounded_int(
                patch.get("sync_interval_seconds"),
                current["sync_interval_seconds"],
                minimum=30,
                maximum=3600,
                label="行情同步间隔",
            ),
            "orderbook_interval_seconds": _bounded_int(
                patch.get("orderbook_interval_seconds"),
                current["orderbook_interval_seconds"],
                minimum=15,
                maximum=600,
                label="盘口快照间隔",
            ),
            "execution_poll_seconds": _bounded_int(
                patch.get("execution_poll_seconds"),
                current["execution_poll_seconds"],
                minimum=5,
                maximum=300,
                label="执行轮询间隔",
            ),
            "signal_follow_enabled": (
                bool(patch["signal_follow_enabled"])
                if "signal_follow_enabled" in patch and patch["signal_follow_enabled"] is not None
                else current["signal_follow_enabled"]
            ),
            "signal_poll_seconds": _bounded_int(
                patch.get("signal_poll_seconds"),
                current["signal_poll_seconds"],
                minimum=5,
                maximum=300,
                label="信号轮询间隔",
            ),
        }
        self.store.put_record(_FEATURE_KIND, _FEATURE_KEY, merged, _SCOPE)
        return merged

    def snapshot(self) -> RuntimeConfigView:
        return {
            "okx": {
                "demo": self.summarize_okx("demo"),
                "live": self.summarize_okx("live"),
            },
            "telegram": self.summarize_telegram(),
            "features": self.effective_features(),
            "watched_symbols": self.store.list_watched_symbols(),
        }
