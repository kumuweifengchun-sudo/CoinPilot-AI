"""执行引擎实时事件广播（WebSocket 订阅队列）与可选 Telegram Bot 告警推送。"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Literal

import httpx

logger = logging.getLogger(__name__)
AlertLevel = Literal["info", "warning", "critical"]
_BJ = timezone(timedelta(hours=8))

_EVENT_ICONS: dict[str, str] = {
    "order_executed": "📈",
    "instance_started": "🚀",
    "instance_error": "❌",
    "kill_switch": "🚨",
    "protection_failed_emergency_close": "🛑",
    "candle_gap": "⚠️",
    "reconcile_external_close": "🔔",
    "reconcile_phantom_position": "🚨",
    "trailing_stop_failed": "⚠️",
    "order_failed": "⚠️",
    "order_uncertain": "🚨",
    "risk_blocked": "🛡️",
}


def format_telegram_event(event: Mapping[str, object]) -> tuple[str, dict[str, object]]:
    """将执行引擎事件格式化为手机易读的 Telegram 文本与快捷内联按钮。"""
    env_raw = str(event.get("env") or "demo")
    env_tag = "🔴 实盘 LIVE" if env_raw == "live" else "🔵 模拟 DEMO"
    level = str(event.get("level") or "info").lower()
    ev_type = str(event.get("type") or "")
    title = str(event.get("title") or "")
    message = str(event.get("message") or "")
    if ev_type == "order_executed" and "平仓" in title:
        icon = "✅"
    else:
        icon = _EVENT_ICONS.get(ev_type, "🚨" if level == "critical" else "⚠️" if level == "warning" else "ℹ️")
    raw_ts = event.get("time")
    ts_val = float(raw_ts) if isinstance(raw_ts, (int, float)) else time.time()
    stamp = datetime.fromtimestamp(ts_val, tz=_BJ).strftime("%Y-%m-%d %H:%M:%S")

    text = (
        f"{icon} [{env_tag} · {level.upper()}]\n"
        f"{title}\n"
        f"━━━━━━━━━━━━━━\n"
        f"{message}\n"
        f"🕒 {stamp} (UTC+8)"
    )
    buttons: list[list[dict[str, str]]] = [
        [
            {"text": "📊 账户状态", "callback_data": "cmd:status"},
            {"text": "📦 当前持仓", "callback_data": "cmd:pos"},
            {"text": "⚙️ 策略列表", "callback_data": "cmd:strategies"},
        ]
    ]
    if level in ("warning", "critical") or ev_type in ("order_executed", "instance_started"):
        buttons.append([
            {"text": f"🚨 急停 {env_raw.upper()}", "callback_data": f"ask:kill:{env_raw}:0"},
            {"text": "🔄 立即对账", "callback_data": "cmd:reconcile"},
        ])
    return text, {"inline_keyboard": buttons}


class AlertNotifier:
    """将执行引擎事件广播到桌面端 WebSocket，并按需异步推送到 Telegram Bot。"""

    def __init__(
        self,
        *,
        telegram_bot_token: str = "",
        telegram_chat_id: str = "",
        telegram_active: bool = True,
        timeout: float = 8.0,
    ) -> None:
        self._bot_token = telegram_bot_token.strip()
        self._chat_id = telegram_chat_id.strip()
        self._telegram_active = bool(telegram_active)
        self._timeout = timeout
        self._subscribers: set[asyncio.Queue[dict[str, object]]] = set()
        self._client: httpx.AsyncClient | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self.recent_events: list[dict[str, object]] = []

    @property
    def telegram_enabled(self) -> bool:
        return bool(self._telegram_active and self._bot_token and self._chat_id)

    @property
    def telegram_credentials(self) -> tuple[bool, str, str]:
        return self._telegram_active, self._bot_token, self._chat_id

    def reconfigure(
        self,
        *,
        enabled: bool,
        telegram_bot_token: str,
        telegram_chat_id: str,
    ) -> None:
        self._telegram_active = bool(enabled)
        self._bot_token = telegram_bot_token.strip()
        self._chat_id = telegram_chat_id.strip()

    async def send_test(self, text: str | None = None) -> tuple[bool, str]:
        if not (self._bot_token and self._chat_id):
            return False, "尚未配置 Telegram Bot Token 或 Chat ID"
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(self._timeout))
        message = text or (
            "[CoinPilot AI · 测试通知 · INFO]\n"
            "Telegram 告警通道测试成功\n"
            "云端服务器当前可正常向你的 Telegram 推送量化成交与风控告警。"
        )
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        try:
            response = await self._client.post(
                url,
                json={"chat_id": self._chat_id, "text": message, "disable_web_page_preview": True},
            )
            if response.status_code >= 400:
                return False, f"Telegram 返回 HTTP {response.status_code}，请核对 Bot Token 与 Chat ID"
            payload = response.json()
            if isinstance(payload, dict) and payload.get("ok") is True:
                return True, "测试推送已发送至 Telegram"
            return False, "Telegram 响应未确认成功"
        except Exception as exc:
            # 严禁泄露含 Bot Token 的请求地址
            return False, f"连接 Telegram 接口失败（{type(exc).__name__}）"

    def subscribe(self) -> asyncio.Queue[dict[str, object]]:
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, object]]) -> None:
        self._subscribers.discard(queue)

    async def emit(
        self,
        *,
        env: str,
        event_type: str,
        title: str,
        message: str,
        level: AlertLevel = "info",
        data: Mapping[str, object] | None = None,
        push_telegram: bool = False,
    ) -> dict[str, object]:
        event: dict[str, object] = {
            "time": time.time(),
            "env": env,
            "type": event_type,
            "level": level,
            "title": title,
            "message": message,
            "data": dict(data) if data is not None else {},
        }
        self.recent_events.append(event)
        if len(self.recent_events) > 200:
            self.recent_events = self.recent_events[-200:]

        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

        if push_telegram and self.telegram_enabled:
            task = asyncio.create_task(self._send_telegram(event))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        return event

    async def _send_telegram(self, event: Mapping[str, object]) -> None:
        if not self.telegram_enabled:
            return
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(self._timeout))
        text, reply_markup = format_telegram_event(event)
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        try:
            response = await self._client.post(
                url,
                json={
                    "chat_id": self._chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                    "reply_markup": reply_markup,
                },
            )
            if response.status_code >= 400:
                logger.warning("Telegram 告警发送返回 HTTP %s", response.status_code)
        except Exception as exc:
            # 严禁在日志中输出完整 URL（包含 bot token）
            logger.warning("Telegram 告警发送失败：%s", type(exc).__name__)

    async def close(self) -> None:
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        self._background_tasks.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None
