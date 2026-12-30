"""Telegram 双向交互指令控制器（基于 Bot API getUpdates 长轮询）。

安全边界：
1. 严格使用恒定时间比对校验 chat_id，仅响应配置的目标会话，其他来源一律静默忽略；
2. 所有策略启停、急停、全平与对账均经由 ExecutionEngine 统一执行并记录完整审计日志；
3. 急停、急停并全平、解除急停均采用两步内联按钮二次确认，防止手机误触；
4. 任何日志与返回值均严禁输出 Bot Token。
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import hmac
import logging
from typing import Literal

import httpx

from coinpilot_ai.research.evaluator import Environment
from decimal import Decimal
from coinpilot_ai.trading.models import contracts_to_notional, format_notional_u, number
from .execution import ExecutionEngine
from .notify import format_telegram_event
from .signal_follower import SignalFollowerManager
from .syncer import MarketSyncer

logger = logging.getLogger(__name__)
_BJ = timezone(timedelta(hours=8))

_BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "menu", "description": "打开快捷操作面板"},
    {"command": "status", "description": "查看模拟盘与实盘账户及运行总览"},
    {"command": "pos", "description": "查看当前在手持仓详情"},
    {"command": "strategies", "description": "查看并一键控制策略实例"},
    {"command": "inst_budget", "description": "设置规则策略本金预算与计仓模式"},
    {"command": "signals", "description": "查看并控制公开信号跟单频道"},
    {"command": "sig_set", "description": "设置信号跟单频道参数（预算/杠杆/比例/止损）"},
    {"command": "reconcile", "description": "立即执行持仓与订单对账"},
    {"command": "kill", "description": "触发全局一键急停（二次确认）"},
    {"command": "resume", "description": "解除全局一键急停（二次确认）"},
    {"command": "examples", "description": "发送各类提醒消息样式示例"},
]


def _main_menu_markup() -> dict[str, object]:
    return {
        "inline_keyboard": [
            [
                {"text": "📊 账户与运行状态", "callback_data": "cmd:status"},
                {"text": "📦 当前持仓", "callback_data": "cmd:pos"},
            ],
            [
                {"text": "⚙️ 策略实例控制", "callback_data": "cmd:strategies"},
                {"text": "📡 信号跟单", "callback_data": "cmd:signals"},
            ],
            [
                {"text": "🔄 立即对账", "callback_data": "cmd:reconcile"},
            ],
            [
                {"text": "🚨 急停 DEMO", "callback_data": "ask:kill:demo:0"},
                {"text": "🚨 急停 LIVE", "callback_data": "ask:kill:live:0"},
            ],
            [
                {"text": "🛑 急停并全平 DEMO", "callback_data": "ask:kill:demo:1"},
                {"text": "🛑 急停并全平 LIVE", "callback_data": "ask:kill:live:1"},
            ],
            [
                {"text": "✅ 解除急停 DEMO", "callback_data": "ask:resume:demo"},
                {"text": "✅ 解除急停 LIVE", "callback_data": "ask:resume:live"},
            ],
        ]
    }


def _env_badge(env: str) -> str:
    return "🔴 实盘 LIVE" if env == "live" else "🔵 模拟 DEMO"


def _status_cn(status: str) -> str:
    return {
        "idle": "待启动",
        "warming_up": "预热中",
        "running": "运行中",
        "reduce_only": "仅减仓",
        "paused": "已暂停",
        "stopped": "已停止",
        "error_halted": "异常停机",
    }.get(status, status)


def _fmt_2f(value: object, *, signed: bool = False) -> str:
    if value in (None, "", "—"):
        return "—"
    try:
        val = number(value)
    except ValueError:
        return str(value)
    if signed:
        sign = "+" if val > 0 else ""
        return f"{sign}{val:,.2f}"
    return f"{val:,.2f}"


def build_sample_alerts() -> list[dict[str, object]]:
    """构造带明确演示标记的全套提醒样式样例（模拟/实盘、开仓/平仓/止损/急停）。"""
    now = datetime.now(tz=_BJ).timestamp()
    return [
        {
            "time": now,
            "env": "demo",
            "type": "order_executed",
            "level": "info",
            "title": "【示例演示】开仓订单已提交：BTC-USDT-SWAP",
            "message": "来源=strategy · 方向=做多 · 名义仓位=4,421.03 U · 状态=filled · 均价=88,420.50 · 已挂硬止损 86,200.00\n（此为样式演示，非真实成交）",
        },
        {
            "time": now,
            "env": "demo",
            "type": "order_executed",
            "level": "info",
            "title": "【示例演示】平仓订单已提交：BTC-USDT-SWAP",
            "message": "来源=strategy · 方向=平多 · 名义仓位=4,557.50 U · 状态=filled · 均价=91,150.00 · 原因=追踪止损止盈\n（此为样式演示，非真实成交）",
        },
        {
            "time": now,
            "env": "live",
            "type": "reconcile_external_close",
            "level": "warning",
            "title": "【示例演示】对账同步外部平仓：ETH-USDT-SWAP",
            "message": "策略 4H EMA双均线 (ETH-USDT-SWAP) 持仓已在交易所侧归零（可能触发交易所硬止损或手动平仓），本地状态已同步。\n（此为样式演示，非真实交易）",
        },
        {
            "time": now,
            "env": "live",
            "type": "kill_switch",
            "level": "critical",
            "title": "【示例演示】全局一键急停已激活",
            "message": "原因：手机 Telegram 远程急停；已暂停策略 2 个，撤单 1 笔，紧急平仓 0 笔。\n（此为样式演示，当前账户未受影响）",
        },
    ]


class TelegramBotController:
    """基于 getUpdates 长轮询的双向 Telegram 控制台，支持热启停与配置热切换。"""

    def __init__(
        self,
        engine: ExecutionEngine,
        syncer: MarketSyncer,
        *,
        enabled: bool = False,
        bot_token: str = "",
        chat_id: str = "",
        poll_timeout: int = 25,
        signal_follower: SignalFollowerManager | None = None,
    ) -> None:
        self.engine = engine
        self.syncer = syncer
        self.signal_follower = signal_follower
        self._enabled = bool(enabled)
        self._bot_token = bot_token.strip()
        self._chat_id = chat_id.strip()
        self._poll_timeout = max(5, min(int(poll_timeout), 50))
        self._client: httpx.AsyncClient | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._offset: int | None = None
        self._commands_registered = False

    @property
    def active(self) -> bool:
        return bool(self._enabled and self._bot_token and self._chat_id)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _is_authorized_chat(self, chat_id: object) -> bool:
        if not self._chat_id or chat_id is None:
            return False
        return hmac.compare_digest(str(chat_id).strip(), self._chat_id)

    def start(self) -> None:
        if not self.active:
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._poll_loop(), name="coinpilot-telegram-bot")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def reconfigure(self, *, enabled: bool, bot_token: str, chat_id: str) -> None:
        new_enabled = bool(enabled)
        new_token = bot_token.strip()
        new_chat = chat_id.strip()
        changed = (new_enabled, new_token, new_chat) != (self._enabled, self._bot_token, self._chat_id)
        if not changed and (not self.active or self.running):
            return
        await self.stop()
        self._enabled = new_enabled
        self._bot_token = new_token
        self._chat_id = new_chat
        self._offset = None
        self._commands_registered = False
        if self.active:
            self.start()

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(float(self._poll_timeout + 12)))
        return self._client

    async def _api_post(self, method: str, payload: Mapping[str, object]) -> dict[str, object] | None:
        if not self._bot_token:
            return None
        client = await self._ensure_client()
        url = f"https://api.telegram.org/bot{self._bot_token}/{method}"
        try:
            resp = await client.post(url, json=dict(payload))
            if resp.status_code >= 400:
                logger.warning("Telegram %s 返回 HTTP %s", method, resp.status_code)
                return None
            data = resp.json()
            return dict(data) if isinstance(data, dict) else None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Telegram %s 异常：%s", method, type(exc).__name__)
            return None

    async def send_message(
        self,
        text: str,
        *,
        reply_markup: Mapping[str, object] | None = None,
    ) -> bool:
        if not (self._bot_token and self._chat_id):
            return False
        payload: dict[str, object] = {
            "chat_id": self._chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = dict(reply_markup)
        data = await self._api_post("sendMessage", payload)
        return bool(data and data.get("ok") is True)

    async def send_sample_alerts(self) -> tuple[bool, int]:
        """向绑定聊天发送一组明确标记为示例的提醒消息及快捷控制菜单。"""
        if not (self._bot_token and self._chat_id):
            return False, 0
        sent = 0
        for ev in build_sample_alerts():
            text, markup = format_telegram_event(ev)
            if await self.send_message(text, reply_markup=markup):
                sent += 1
            await asyncio.sleep(0.25)
        menu_ok = await self.send_message(
            "🤖 CoinPilot AI 手机快捷控制台已启用！\n"
            "你可以直接点击下方按钮，或回复中文关键词（状态 / 持仓 / 策略 / 对账 / 急停 / 解除急停 / 示例）进行远程操作：",
            reply_markup=_main_menu_markup(),
        )
        if menu_ok:
            sent += 1
        return sent > 0, sent

    async def _poll_loop(self) -> None:
        # 1. 注册 Telegram 客户端底部 `/` 快捷命令列表
        if not self._commands_registered:
            await self._api_post("setMyCommands", {"commands": _BOT_COMMANDS})
            self._commands_registered = True

        # 2. 启动时跳过历史积压消息，避免容器重启重放旧控制指令
        drain = await self._api_post("getUpdates", {"timeout": 0, "limit": 100})
        if drain is not None:
            drain_rows = drain.get("result")
            if isinstance(drain_rows, list):
                ids = [int(u["update_id"]) for u in drain_rows if isinstance(u, dict) and isinstance(u.get("update_id"), int)]
                if ids:
                    self._offset = max(ids) + 1

        while not self._stop_event.is_set() and self.active:
            params: dict[str, object] = {
                "timeout": self._poll_timeout,
                "allowed_updates": ["message", "callback_query"],
            }
            if self._offset is not None:
                params["offset"] = self._offset
            data = await self._api_post("getUpdates", params)
            updates = data.get("result") if data is not None else None
            if not isinstance(updates, list):
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    continue
                break

            for update in updates:
                if not isinstance(update, dict):
                    continue
                upd_id = update.get("update_id")
                if isinstance(upd_id, int):
                    self._offset = upd_id + 1
                try:
                    await self.handle_update(update)
                except Exception as exc:
                    logger.warning("处理 Telegram 指令异常：%s", exc)

    async def handle_update(self, update: Mapping[str, object]) -> tuple[str, dict[str, object] | None] | None:
        """解析并执行单条 Telegram Update；返回值便于单元测试直接断言。"""
        callback = update.get("callback_query")
        if isinstance(callback, Mapping):
            cb_id = str(callback.get("id") or "")
            msg = callback.get("message")
            chat = msg.get("chat") if isinstance(msg, Mapping) else None
            chat_id = chat.get("id") if isinstance(chat, Mapping) else None
            if not self._is_authorized_chat(chat_id):
                return None
            if cb_id:
                await self._api_post("answerCallbackQuery", {"callback_query_id": cb_id})
            data = str(callback.get("data") or "").strip()
            reply = await self._dispatch_callback(data)
            if reply is not None:
                await self.send_message(reply[0], reply_markup=reply[1])
            return reply

        message = update.get("message")
        if isinstance(message, Mapping):
            chat = message.get("chat")
            chat_id = chat.get("id") if isinstance(chat, Mapping) else None
            if not self._is_authorized_chat(chat_id):
                return None
            raw_text = str(message.get("text") or "").strip()
            if not raw_text:
                return None
            reply = await self._dispatch_text(raw_text)
            if reply is not None:
                await self.send_message(reply[0], reply_markup=reply[1])
            return reply
        return None

    async def _dispatch_text(self, raw_text: str) -> tuple[str, dict[str, object] | None] | None:
        parts = raw_text.strip().split()
        if not parts:
            return None
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]

        if cmd in ("/start", "/help", "/menu", "菜单", "帮助"):
            return (
                "🤖 CoinPilot AI · 手机远程控制台\n"
                "支持点击按钮或直接发送中文/斜杠指令：\n"
                "• 状态 (/status) — 查看模拟盘/实盘总览\n"
                "• 持仓 (/pos) — 查看所有在手持仓与盈亏\n"
                "• 策略 (/strategies) — 策略列表、启停与设预算 (/inst_budget)\n"
                "• 跟单 (/signals) — 频道启停、拉取与改参数 (/sig_set)\n"
                "• 对账 (/reconcile) — 立即同步交易所持仓与挂单\n"
                "• 急停 (/kill) / 解除急停 (/resume) — 二次确认总闸\n"
                "• 示例 (/examples) — 发送各类提醒样式演示",
                _main_menu_markup(),
            )
        if cmd in ("/status", "状态", "总览"):
            return await self._render_status()
        if cmd in ("/pos", "/positions", "持仓", "仓位"):
            return await self._render_positions()
        if cmd in ("/strategies", "/list", "策略"):
            return await self._render_strategies()
        if cmd in ("/signals", "/follow", "跟单", "频道"):
            return await self._render_signals()
        if cmd in ("/reconcile", "对账"):
            return await self._run_reconcile()
        if cmd in ("/kill", "急停", "一键急停"):
            return (
                "🚨 请选择要触发全局一键急停的环境（二次确认防误触）：",
                {
                    "inline_keyboard": [
                        [
                            {"text": "🚨 仅急停 DEMO", "callback_data": "do:kill:demo:0"},
                            {"text": "🛑 急停并全平 DEMO", "callback_data": "do:kill:demo:1"},
                        ],
                        [
                            {"text": "🚨 仅急停 LIVE", "callback_data": "do:kill:live:0"},
                            {"text": "🛑 急停并全平 LIVE", "callback_data": "do:kill:live:1"},
                        ],
                        [{"text": "取消", "callback_data": "cmd:cancel"}],
                    ]
                },
            )
        if cmd in ("/resume", "解除急停"):
            return (
                "✅ 请选择要解除全局急停的环境（解除后策略需手动重新启动）：",
                {
                    "inline_keyboard": [
                        [
                            {"text": "✅ 解除 DEMO 急停", "callback_data": "do:resume:demo"},
                            {"text": "✅ 解除 LIVE 急停", "callback_data": "do:resume:live"},
                        ],
                        [{"text": "取消", "callback_data": "cmd:cancel"}],
                    ]
                },
            )
        if cmd in ("/examples", "示例"):
            _, count = await self.send_sample_alerts()
            return (f"已发送 {count} 条示例消息。", None)

        # 快捷文本命令控制指定实例：/start_inst demo inst_xxx 或 /pause inst_xxx
        action_map: dict[str, Literal["start", "pause", "reduce_only", "stop"]] = {
            "/start_inst": "start",
            "/pause": "pause",
            "/reduce": "reduce_only",
            "/stop": "stop",
        }
        if cmd in action_map and args:
            if len(args) >= 2 and args[0] in ("demo", "live"):
                env: Environment = "live" if args[0] == "live" else "demo"
                inst_id = args[1]
            else:
                env, inst_id = "demo", args[0]
            return await self._control_instance(env, inst_id, action_map[cmd])

        if cmd == "/inst_budget":
            return await self._handle_inst_budget_cmd(args)
        if cmd == "/sig_set":
            return await self._handle_sig_set_cmd(args)
        if cmd == "/sig_on" and args:
            return await self._set_signal_channel_enabled(args[0], True)
        if cmd == "/sig_off" and args:
            return await self._set_signal_channel_enabled(args[0], False)
        if cmd == "/sig_all_on":
            return await self._set_all_signal_channels(True)
        if cmd == "/sig_all_off":
            return await self._set_all_signal_channels(False)

        return (
            "未识别的指令。回复「菜单」「状态」「持仓」「策略」「跟单」「对账」「急停」或点击下方按钮操作：",
            _main_menu_markup(),
        )

    async def _dispatch_callback(self, data: str) -> tuple[str, dict[str, object] | None] | None:
        tokens = data.split(":")
        if not tokens:
            return None
        kind = tokens[0]

        if kind == "cmd" and len(tokens) >= 2:
            sub = tokens[1]
            if sub == "menu":
                return ("🤖 快捷操作菜单：", _main_menu_markup())
            if sub == "status":
                return await self._render_status()
            if sub == "pos":
                return await self._render_positions()
            if sub == "strategies":
                return await self._render_strategies()
            if sub == "signals":
                return await self._render_signals()
            if sub == "reconcile":
                return await self._run_reconcile()
            if sub == "cancel":
                return ("已取消操作。", None)
            return None

        if kind == "ask" and len(tokens) >= 3:
            action = tokens[1]
            env: Environment = "live" if tokens[2] == "live" else "demo"
            if action == "kill" and len(tokens) >= 4:
                close_all = tokens[3] == "1"
                label = "急停并市价全平所有持仓" if close_all else "一键急停（暂停策略并撤挂单）"
                return (
                    f"⚠️ 二次确认：确定对 {_env_badge(env)} 执行「{label}」吗？",
                    {
                        "inline_keyboard": [
                            [
                                {"text": f"✅ 确认执行 ({env.upper()})", "callback_data": f"do:kill:{env}:{1 if close_all else 0}"},
                                {"text": "取消", "callback_data": "cmd:cancel"},
                            ]
                        ]
                    },
                )
            if action == "resume":
                return (
                    f"⚠️ 二次确认：确定解除 {_env_badge(env)} 的全局一键急停吗？",
                    {
                        "inline_keyboard": [
                            [
                                {"text": f"✅ 确认解除 ({env.upper()})", "callback_data": f"do:resume:{env}"},
                                {"text": "取消", "callback_data": "cmd:cancel"},
                            ]
                        ]
                    },
                )
            if action == "inst_all":
                batch_act = tokens[2]
                if batch_act in ("pause", "stop"):
                    act_label = "暂停全部运行中的规则策略" if batch_act == "pause" else "停止全部规则策略"
                    return (
                        f"⚠️ 二次确认：确定「{act_label}」吗？",
                        {
                            "inline_keyboard": [
                                [
                                    {"text": f"✅ 确认{act_label}", "callback_data": f"do:inst_all:{batch_act}"},
                                    {"text": "取消", "callback_data": "cmd:cancel"},
                                ]
                            ]
                        },
                    )
            if action == "sig_env" and len(tokens) >= 4:
                channel_id = tokens[2]
                target_env: Environment = "live" if tokens[3] == "live" else "demo"
                return (
                    f"⚠️ 二次确认：确定将信号频道 `{channel_id}` 切换到 {_env_badge(target_env)} 吗？",
                    {
                        "inline_keyboard": [
                            [
                                {"text": f"✅ 确认切换为 {target_env.upper()}", "callback_data": f"do:sig_env:{channel_id}:{target_env}"},
                                {"text": "取消", "callback_data": "cmd:cancel"},
                            ]
                        ]
                    },
                )
            if action == "sig_close" and len(tokens) >= 6:
                close_env: Environment = "live" if tokens[2] == "live" else "demo"
                cid, inst, side = tokens[3], tokens[4], tokens[5]
                return (
                    f"⚠️ 二次确认：确定市价平掉 {_env_badge(close_env)} 跟单仓位 `{cid} / {inst} / {side}` 吗？",
                    {
                        "inline_keyboard": [
                            [
                                {"text": "✅ 确认平仓", "callback_data": f"do:sig_close:{close_env}:{cid}:{inst}:{side}"},
                                {"text": "取消", "callback_data": "cmd:cancel"},
                            ]
                        ]
                    },
                )
            return None

        if kind == "do" and len(tokens) >= 3:
            action = tokens[1]
            env = "live" if tokens[2] == "live" else "demo"
            if action == "kill" and len(tokens) >= 4:
                close_all = tokens[3] == "1"
                res = await self.engine.trigger_kill_switch(
                    env,
                    True,
                    reason="Telegram 手机远程急停并全平" if close_all else "Telegram 手机远程一键急停",
                    emergency_close_all=close_all,
                )
                paused = res.get("paused_instances")
                canceled = res.get("canceled_orders")
                closed = res.get("closed_positions")
                p_cnt = len(paused) if isinstance(paused, list) else 0
                c_cnt = len(canceled) if isinstance(canceled, list) else 0
                cl_cnt = len(closed) if isinstance(closed, list) else 0
                return (
                    f"🚨 已执行 {_env_badge(env)} 全局急停：\n"
                    f"• 暂停策略：{p_cnt} 个\n"
                    f"• 撤销挂单：{c_cnt} 笔\n"
                    f"• 紧急平仓：{cl_cnt} 笔",
                    _main_menu_markup(),
                )
            if action == "resume":
                await self.engine.trigger_kill_switch(env, False, reason="Telegram 手机远程解除急停")
                return (f"✅ 已解除 {_env_badge(env)} 全局急停，可按需在「策略列表」中重新启动策略。", _main_menu_markup())
            if action == "inst_all":
                batch_act = tokens[2]
                if batch_act in ("pause", "stop"):
                    typed_batch: Literal["pause", "stop"] = batch_act
                    return await self._batch_control_instances(typed_batch)
            if action == "sig_env" and len(tokens) >= 4:
                cid = tokens[2]
                target_env = "live" if tokens[3] == "live" else "demo"
                return await self._switch_signal_env(cid, target_env)
            if action == "sig_close" and len(tokens) >= 6:
                close_env = "live" if tokens[2] == "live" else "demo"
                cid, inst, side_raw = tokens[3], tokens[4], tokens[5]
                if side_raw in ("long", "short"):
                    typed_side: Literal["long", "short"] = "long" if side_raw == "long" else "short"
                    return await self._close_signal_pos(close_env, cid, inst, typed_side)
            return None

        if kind == "inst" and len(tokens) >= 4:
            action_raw = tokens[1]
            env = "live" if tokens[2] == "live" else "demo"
            inst_id = tokens[3]
            if action_raw in ("start", "pause", "reduce_only", "stop"):
                typed_action: Literal["start", "pause", "reduce_only", "stop"] = action_raw
                return await self._control_instance(env, inst_id, typed_action)

        if kind == "ib" and len(tokens) >= 3:
            env = "live" if tokens[1] == "live" else "demo"
            inst_id = tokens[2]
            return await self._render_instance_budget_menu(env, inst_id)

        if kind == "ibset" and len(tokens) >= 5:
            env = "live" if tokens[1] == "live" else "demo"
            inst_id, mode_tok, amt_tok = tokens[2], tokens[3], tokens[4]
            s_mode: Literal["account_equity", "fixed_budget"] = "fixed_budget" if mode_tok == "fixed" else "account_equity"
            b_val: str | None = None if amt_tok in ("none", "0", "clear") else amt_tok
            return await self._apply_instance_budget(env, inst_id, s_mode, b_val)

        if kind == "sp" and len(tokens) >= 2:
            return await self._render_signal_params_menu(tokens[1])

        if kind == "spset" and len(tokens) >= 4:
            return await self._apply_signal_quick_param(tokens[1], tokens[2], tokens[3])

        if kind == "sig" and len(tokens) >= 2:
            sig_action = tokens[1]
            if sig_action == "all_on":
                return await self._set_all_signal_channels(True)
            if sig_action == "all_off":
                return await self._set_all_signal_channels(False)
            if len(tokens) >= 3:
                channel_id = tokens[2]
                if sig_action == "toggle":
                    return await self._toggle_signal_channel(channel_id)
                if sig_action == "poll":
                    return await self._poll_signal_channel(channel_id)
        return None

    async def _render_status(self) -> tuple[str, dict[str, object]]:
        lines = ["📊 CoinPilot AI 运行总览"]
        for env_name in ("demo", "live"):
            env: Environment = env_name
            st = await self.engine.status_summary(env)
            rp = st.get("risk_policy")
            counts = st.get("instance_counts")
            acct = st.get("account")
            configured = bool(st.get("configured"))
            ks = bool(rp.get("kill_switch")) if isinstance(rp, dict) else False
            total_inst = counts.get("total", 0) if isinstance(counts, dict) else 0
            running_inst = counts.get("running", 0) if isinstance(counts, dict) else 0
            eq = _fmt_2f(acct.get("total_eq")) if isinstance(acct, dict) else "—"
            pos_list = acct.get("open_positions") if isinstance(acct, dict) else []
            pos_cnt = len(pos_list) if isinstance(pos_list, list) else 0
            lines.append(
                f"\n{_env_badge(env)}\n"
                f"• 密钥：{'已连接' if configured else '未配置'} ｜ 急停：{'🚨已激活' if ks else '正常'}\n"
                f"• 权益：{eq} U ｜ 持仓：{pos_cnt} 个\n"
                f"• 策略：运行 {running_inst} / 共 {total_inst} 个"
            )
        sync = self.syncer.status()
        lines.append(
            f"\n🛰 行情采集：{'运行中' if sync['running'] else '已停'} · "
            f"{len(sync['watched_symbols'])} 币种 · 已完成 {sync['cycles_completed']} 轮"
        )
        return "\n".join(lines), _main_menu_markup()

    async def _render_positions(self) -> tuple[str, dict[str, object]]:
        lines = ["📦 当前在手持仓"]
        any_pos = False
        for env_name in ("demo", "live"):
            env: Environment = env_name
            snap = await self.engine.account_snapshot(env)
            if not snap.get("configured"):
                continue
            raw_pos = snap.get("positions")
            positions = raw_pos if isinstance(raw_pos, list) else []
            lines.append(f"\n{_env_badge(env)}（{len(positions)} 笔）：")
            if not positions:
                lines.append("  暂无持仓")
                continue
            any_pos = True
            for p in positions[:10]:
                if not isinstance(p, dict):
                    continue
                inst = str(p.get("instId") or "")
                side = str(p.get("posSide") or "")
                sz = str(p.get("pos") or "0")
                avg_raw = p.get("avgPx")
                avg_text = _fmt_2f(avg_raw)
                upl_text = _fmt_2f(p.get("upl") or Decimal(0), signed=True)
                lever = str(p.get("lever") or "")
                notional_text = format_notional_u(p.get("notionalUsd"))
                if notional_text == "—" and inst and avg_raw not in (None, "", "—"):
                    spec = await asyncio.to_thread(self.engine.store.get_instrument, inst)
                    if spec is not None:
                        try:
                            notional_text = format_notional_u(contracts_to_notional(sz, avg_raw, spec))
                        except ValueError:
                            notional_text = f"{sz} 张"
                lines.append(f"  • {inst} [{side} {lever}x] 名义={notional_text} 均价={avg_text} 浮盈={upl_text} U")
        if not any_pos:
            lines.append("\n当前模拟盘与实盘均空仓。")
        return "\n".join(lines), _main_menu_markup()

    async def _render_strategies(self) -> tuple[str, dict[str, object]]:
        lines = ["⚙️ 云端策略实例列表"]
        keyboard: list[list[dict[str, str]]] = []
        found = 0
        for env_name in ("demo", "live"):
            env: Environment = env_name
            items = await asyncio.to_thread(self.engine.list_instances, env)
            if not items:
                continue
            lines.append(f"\n{_env_badge(env)}：")
            for item in items[:8]:
                found += 1
                inst_id = str(item.get("instance_id") or "")
                name = str(item.get("name") or inst_id)
                symbol = str(item.get("instrument") or "")
                bar = str(item.get("bar") or "")
                st = str(item.get("status") or "idle")
                err = str(item.get("last_error") or "")
                err_note = f" ⚠️{err[:40]}" if err else ""
                b_val = item.get("budget_usdt")
                b_mode = str(item.get("sizing_mode") or "account_equity")
                if b_mode == "fixed_budget" and b_val:
                    budget_tag = f"固定本金 {b_val}U"
                elif b_val:
                    budget_tag = f"复利封顶 {b_val}U"
                else:
                    budget_tag = "全账户复利"
                lines.append(f"  • {name}\n    {symbol} {bar} ｜ {budget_tag} ｜ 状态：{_status_cn(st)} ｜ ID: {inst_id}{err_note}")
                short = symbol.replace("-USDT-SWAP", "")
                if st in ("running", "warming_up", "reduce_only"):
                    keyboard.append([
                        {"text": f"⏸ 暂停 {short}", "callback_data": f"inst:pause:{env}:{inst_id}"},
                        {"text": f"📉 仅减仓", "callback_data": f"inst:reduce_only:{env}:{inst_id}"},
                        {"text": f"💰 设预算", "callback_data": f"ib:{env}:{inst_id}"},
                        {"text": f"⏹ 停止", "callback_data": f"inst:stop:{env}:{inst_id}"},
                    ])
                else:
                    keyboard.append([
                        {"text": f"▶️ 启动 {short} ({env})", "callback_data": f"inst:start:{env}:{inst_id}"},
                        {"text": f"💰 设预算", "callback_data": f"ib:{env}:{inst_id}"},
                        {"text": f"⏹ 停止", "callback_data": f"inst:stop:{env}:{inst_id}"},
                    ])
        if found == 0:
            lines.append("\n暂无策略实例，请先在桌面端“量化总控台”创建实例。")
        else:
            lines.append("\n快捷命令：/inst_budget <demo|live> <id> <fixed|equity> [本金U]")
            lines.append("启停命令：/start_inst <id> · /pause <id> · /reduce <id> · /stop <id>")
            keyboard.append([
                {"text": "⏸ 暂停全部策略", "callback_data": "ask:inst_all:pause"},
                {"text": "⏹ 停止全部策略", "callback_data": "ask:inst_all:stop"},
            ])
        keyboard.append([
            {"text": "🔄 刷新列表", "callback_data": "cmd:strategies"},
            {"text": "🏠 主菜单", "callback_data": "cmd:menu"},
        ])
        return "\n".join(lines), {"inline_keyboard": keyboard}

    async def _batch_control_instances(self, action: Literal["pause", "stop"]) -> tuple[str, dict[str, object]]:
        changed: list[str] = []
        for env_name in ("demo", "live"):
            env: Environment = env_name
            items = await asyncio.to_thread(self.engine.list_instances, env)
            for item in items:
                st = str(item.get("status") or "")
                inst_id = str(item.get("instance_id") or "")
                if not inst_id:
                    continue
                if action == "pause" and st not in ("running", "warming_up", "reduce_only"):
                    continue
                if action == "stop" and st == "stopped":
                    continue
                try:
                    await self.engine.transition_instance(env, inst_id, action)
                    changed.append(f"{env}:{inst_id}")
                except Exception as exc:
                    logger.warning("批量控制策略 %s 失败：%s", inst_id, exc)
        label = "暂停" if action == "pause" else "停止"
        return (
            f"✅ 已批量{label} {len(changed)} 个策略实例。",
            {"inline_keyboard": [[{"text": "⚙️ 返回策略列表", "callback_data": "cmd:strategies"}, {"text": "📊 查看状态", "callback_data": "cmd:status"}]]},
        )

    async def _control_instance(
        self,
        env: Environment,
        instance_id: str,
        action: Literal["start", "pause", "reduce_only", "stop"],
    ) -> tuple[str, dict[str, object]]:
        try:
            if action == "start":
                row = await self.engine.start_instance(env, instance_id)
            else:
                row = await self.engine.transition_instance(env, instance_id, action)
            name = str(row.get("name") or instance_id)
            st = _status_cn(str(row.get("status") or ""))
            return (
                f"✅ 操作成功：{_env_badge(env)}\n策略「{name}」已切换为：{st}",
                {"inline_keyboard": [[{"text": "⚙️ 返回策略列表", "callback_data": "cmd:strategies"}, {"text": "📊 查看状态", "callback_data": "cmd:status"}]]},
            )
        except Exception as exc:
            return (
                f"❌ 操作失败（{env} / {instance_id}）：{exc}",
                {"inline_keyboard": [[{"text": "⚙️ 返回策略列表", "callback_data": "cmd:strategies"}]]},
            )

    async def _run_reconcile(self) -> tuple[str, dict[str, object]]:
        lines = ["🔄 交易所持仓与订单对账结果"]
        for env_name in ("demo", "live"):
            env: Environment = env_name
            res = await self.engine.reconcile_env(env)
            if not res.get("configured", True) and res.get("orders_checked", 0) == 0 and res.get("instances_checked", 0) == 0:
                lines.append(f"• {_env_badge(env)}：未配置密钥，已跳过")
                continue
            anomalies = res.get("anomalies")
            anom_list = anomalies if isinstance(anomalies, list) else []
            lines.append(
                f"• {_env_badge(env)}：核对订单 {res.get('orders_checked', 0)} 笔 · "
                f"策略 {res.get('instances_checked', 0)} 个 · 异常 {len(anom_list)} 项"
            )
            for item in anom_list[:5]:
                lines.append(f"  ⚠️ {item}")
            if self.signal_follower is not None:
                sig_res = await self.signal_follower.reconcile_positions(env)
                if sig_res.get("checked", 0):
                    lines.append(
                        f"  📡 跟单对账：追踪 {sig_res.get('checked', 0)} 个 · "
                        f"注销归零 {sig_res.get('cleared', 0)} · 同步减仓 {sig_res.get('adjusted', 0)}"
                    )
        return "\n".join(lines), _main_menu_markup()

    async def _render_signals(self) -> tuple[str, dict[str, object]]:
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        channels = await asyncio.to_thread(self.signal_follower.list_channels)
        lines = ["📡 公开信号跟单频道"]
        keyboard: list[list[dict[str, str]]] = []
        if not channels:
            lines.append("\n暂未配置任何监控频道，可通过桌面端或 API 添加。")
        else:
            for item in channels[:10]:
                cid = str(item.get("channel_id") or "")
                ch_name = str(item.get("name") or cid)
                env_str = str(item.get("env") or "demo")
                enabled = bool(item.get("enabled"))
                symbols = item.get("allowed_symbols")
                sym_text = ",".join(str(s).replace("-USDT-SWAP", "") for s in symbols) if isinstance(symbols, list) and symbols else "全部"
                init_pct = str(item.get("initial_margin_pct") or "50")
                b_val = item.get("budget_usdt")
                b_mode = str(item.get("sizing_mode") or "account_equity")
                if b_mode == "fixed_budget" and b_val:
                    budget_tag = f"固定本金{b_val}U"
                elif b_val:
                    budget_tag = f"复利≤{b_val}U"
                else:
                    budget_tag = "全账户复利"
                max_lev = item.get("max_leverage_cap")
                skip_lev = item.get("skip_leverage_above")
                lev_parts: list[str] = [f"≤{max_lev}x" if max_lev else "跟随原杠杆"]
                if skip_lev:
                    lev_parts.append(f">{skip_lev}x跳过")
                lev_text = " / ".join(lev_parts)
                snap_fb = "快照兜底开" if item.get("snapshot_close_fallback", True) else "快照仅告警"
                st = item.get("state")
                last_mid = st.get("last_message_id", 0) if isinstance(st, Mapping) else 0
                last_err = str(st.get("last_error") or "") if isinstance(st, Mapping) else ""
                summary = str(st.get("last_signal_summary") or "") if isinstance(st, Mapping) else ""
                err_note = f"\n    ⚠️ {last_err[:60]}" if last_err else ""
                sum_note = f"\n    最近：{summary[:60]}" if summary else ""
                lines.append(
                    f"\n• {ch_name} ({'✅ 启用' if enabled else '⏸ 暂停'} · {_env_badge(env_str)})\n"
                    f"    币种：{sym_text} ｜ {budget_tag} 首单{init_pct}% ｜ 杠杆：{lev_text}\n"
                    f"    {snap_fb} ｜ 游标：#{last_mid}{sum_note}{err_note}"
                )
                target_env = "live" if env_str == "demo" else "demo"
                env_btn = "🔴切LIVE" if target_env == "live" else "🔵切DEMO"
                keyboard.append([
                    {"text": f"{'⏸ 暂停' if enabled else '▶️ 开启'} {cid}", "callback_data": f"sig:toggle:{cid}"},
                    {"text": "⚙️ 改参数", "callback_data": f"sp:{cid}"},
                    {"text": "🔄 拉取", "callback_data": f"sig:poll:{cid}"},
                    {"text": env_btn, "callback_data": f"ask:sig_env:{cid}:{target_env}"},
                ])
        demo_pos = await asyncio.to_thread(self.signal_follower.list_positions, "demo")
        live_pos = await asyncio.to_thread(self.signal_follower.list_positions, "live")
        if demo_pos or live_pos:
            lines.append(f"\n📌 跟单追踪持仓：DEMO {len(demo_pos)} 个 / LIVE {len(live_pos)} 个")
            for env_tag, plist in (("demo", demo_pos), ("live", live_pos)):
                for p in plist[:6]:
                    p_cid = str(p.get("channel_id") or "")
                    p_inst = str(p.get("instrument") or "")
                    p_side = str(p.get("side") or "")
                    p_sz = str(p.get("local_size") or "")
                    p_lev = str(p.get("leverage") or "")
                    short = p_inst.replace("-USDT-SWAP", "")
                    lines.append(f"  • [{env_tag.upper()}] {p_cid} {p_inst} {p_side} {p_lev}x {p_sz}张")
                    keyboard.append([
                        {"text": f"🧹 平仓 {p_cid} {short} {p_side} ({env_tag.upper()})", "callback_data": f"ask:sig_close:{env_tag}:{p_cid}:{p_inst}:{p_side}"}
                    ])
        if channels:
            lines.append("\n改参数命令：/sig_set <id> mode=fixed budget=200 init=50 max=90 skip_lev=20 sl=5")
            lines.append("快捷命令：/sig_on <id> · /sig_off <id> · /sig_all_on · /sig_all_off")
            keyboard.append([
                {"text": "⏸ 暂停全部跟单", "callback_data": "sig:all_off"},
                {"text": "▶️ 开启全部跟单", "callback_data": "sig:all_on"},
            ])
        keyboard.append([
            {"text": "🔄 刷新频道", "callback_data": "cmd:signals"},
            {"text": "🏠 主菜单", "callback_data": "cmd:menu"},
        ])
        return "\n".join(lines), {"inline_keyboard": keyboard}

    async def _set_signal_channel_enabled(self, channel_id: str, enabled: bool) -> tuple[str, dict[str, object]]:
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        try:
            updated = await asyncio.to_thread(
                self.signal_follower.update_channel, channel_id, {"enabled": enabled}
            )
            state_txt = "已开启" if updated.get("enabled") else "已暂停"
            return (
                f"✅ 信号频道 `{channel_id}` {state_txt}。",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}, {"text": "🏠 主菜单", "callback_data": "cmd:menu"}]]},
            )
        except Exception as exc:
            return (
                f"❌ 更新频道失败（{channel_id}）：{exc}",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}]]},
            )

    async def _set_all_signal_channels(self, enabled: bool) -> tuple[str, dict[str, object]]:
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        channels = await asyncio.to_thread(self.signal_follower.list_channels)
        count = 0
        for item in channels:
            cid = str(item.get("channel_id") or "")
            if cid and bool(item.get("enabled")) != enabled:
                await asyncio.to_thread(self.signal_follower.update_channel, cid, {"enabled": enabled})
                count += 1
        label = "开启" if enabled else "暂停"
        return (
            f"✅ 已批量{label} {count} 个信号跟单频道。",
            {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}, {"text": "🏠 主菜单", "callback_data": "cmd:menu"}]]},
        )

    async def _switch_signal_env(self, channel_id: str, target_env: Environment) -> tuple[str, dict[str, object]]:
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        try:
            await asyncio.to_thread(self.signal_follower.update_channel, channel_id, {"env": target_env})
            return (
                f"✅ 信号频道 `{channel_id}` 已切换为 {_env_badge(target_env)}。",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}, {"text": "🏠 主菜单", "callback_data": "cmd:menu"}]]},
            )
        except Exception as exc:
            return (
                f"❌ 切换环境失败（{channel_id}）：{exc}",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}]]},
            )

    async def _close_signal_pos(
        self,
        env: Environment,
        channel_id: str,
        inst: str,
        side: Literal["long", "short"],
    ) -> tuple[str, dict[str, object]]:
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        try:
            res = await self.signal_follower.close_tracked_position(
                env, channel_id, inst, side, reason="Telegram 手机端手动平掉跟单仓位"
            )
            return (
                f"✅ 跟单仓位处理完成（{env.upper()}）：{channel_id} {inst} {side} -> {res.get('status')}",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}, {"text": "📦 当前持仓", "callback_data": "cmd:pos"}]]},
            )
        except Exception as exc:
            return (
                f"❌ 平仓失败（{channel_id} {inst} {side}）：{exc}",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}]]},
            )

    async def _toggle_signal_channel(self, channel_id: str) -> tuple[str, dict[str, object]]:
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        try:
            current = await asyncio.to_thread(self.signal_follower.get_channel_config, channel_id)
            if current is None:
                return (f"❌ 频道不存在：{channel_id}", _main_menu_markup())
            updated = await asyncio.to_thread(
                self.signal_follower.update_channel, channel_id, {"enabled": not current.enabled}
            )
            state_txt = "已启用" if updated.get("enabled") else "已暂停"
            return (
                f"✅ 信号频道 `{channel_id}` {state_txt}。",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}, {"text": "🏠 主菜单", "callback_data": "cmd:menu"}]]},
            )
        except Exception as exc:
            return (
                f"❌ 切换频道失败（{channel_id}）：{exc}",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}]]},
            )

    async def _poll_signal_channel(self, channel_id: str) -> tuple[str, dict[str, object]]:
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        try:
            res = await self.signal_follower.poll_channel(channel_id)
            new_msgs = res.get("new_messages", 0)
            results = res.get("results")
            sig_cnt = len(results) if isinstance(results, list) else 0
            return (
                f"🔄 频道 `{channel_id}` 拉取完成：新消息 {new_msgs} 条，处理信号 {sig_cnt} 笔。",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}, {"text": "📦 当前持仓", "callback_data": "cmd:pos"}]]},
            )
        except Exception as exc:
            return (
                f"❌ 拉取频道失败（{channel_id}）：{exc}",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}]]},
            )

    # ------------------------------------------------------------------
    # 手机端修改规则策略本金预算与信号频道参数
    # ------------------------------------------------------------------

    async def _render_instance_budget_menu(
        self,
        env: Environment,
        instance_id: str,
    ) -> tuple[str, dict[str, object]]:
        row = await asyncio.to_thread(self.engine.get_instance, env, instance_id)
        if row is None:
            return (
                f"❌ 策略实例不存在：{env} / {instance_id}",
                {"inline_keyboard": [[{"text": "⚙️ 返回策略列表", "callback_data": "cmd:strategies"}]]},
            )
        name = str(row.get("name") or instance_id)
        b_mode = str(row.get("sizing_mode") or "account_equity")
        b_val = row.get("budget_usdt")
        if b_mode == "fixed_budget" and b_val:
            cur_desc = f"固定本金 {b_val} U（不复利）"
        elif b_val:
            cur_desc = f"动态复利（封顶 {b_val} U）"
        else:
            cur_desc = "全账户总权益复利"
        text = (
            f"💰 策略本金预算设置 · {_env_badge(env)}\n"
            f"策略：{name} ({instance_id})\n"
            f"当前：{cur_desc}\n\n"
            f"点击下方快捷档位立即生效，或发送精确命令：\n"
            f"/inst_budget {env} {instance_id} fixed 200\n"
            f"/inst_budget {env} {instance_id} equity"
        )
        keyboard: list[list[dict[str, str]]] = [
            [
                {"text": "固定 100U", "callback_data": f"ibset:{env}:{instance_id}:fixed:100"},
                {"text": "固定 200U", "callback_data": f"ibset:{env}:{instance_id}:fixed:200"},
            ],
            [
                {"text": "固定 500U", "callback_data": f"ibset:{env}:{instance_id}:fixed:500"},
                {"text": "固定 1000U", "callback_data": f"ibset:{env}:{instance_id}:fixed:1000"},
            ],
            [{"text": "📈 全账户复利（取消上限）", "callback_data": f"ibset:{env}:{instance_id}:eq:none"}],
            [
                {"text": "⚙️ 返回策略列表", "callback_data": "cmd:strategies"},
                {"text": "🏠 主菜单", "callback_data": "cmd:menu"},
            ],
        ]
        return text, {"inline_keyboard": keyboard}

    async def _apply_instance_budget(
        self,
        env: Environment,
        instance_id: str,
        sizing_mode: Literal["account_equity", "fixed_budget"],
        budget_usdt: str | None,
    ) -> tuple[str, dict[str, object]]:
        try:
            row = await self.engine.update_instance_budget(
                env,
                instance_id,
                sizing_mode=sizing_mode,
                budget_usdt=budget_usdt,
            )
            name = str(row.get("name") or instance_id)
            if sizing_mode == "fixed_budget" and budget_usdt:
                desc = f"固定本金 {budget_usdt} U（不复利）"
            elif budget_usdt:
                desc = f"动态复利（封顶 {budget_usdt} U）"
            else:
                desc = "全账户总权益复利"
            return (
                f"✅ 已更新策略预算：{_env_badge(env)}\n「{name}」 -> {desc}",
                {"inline_keyboard": [[{"text": "💰 继续调整", "callback_data": f"ib:{env}:{instance_id}"}, {"text": "⚙️ 返回策略列表", "callback_data": "cmd:strategies"}]]},
            )
        except Exception as exc:
            return (
                f"❌ 更新策略预算失败（{env} / {instance_id}）：{exc}",
                {"inline_keyboard": [[{"text": "⚙️ 返回策略列表", "callback_data": "cmd:strategies"}]]},
            )

    async def _handle_inst_budget_cmd(self, args: list[str]) -> tuple[str, dict[str, object]]:
        usage = (
            "💰 用法说明：\n"
            "/inst_budget [demo|live] <策略ID> <fixed|equity> [本金U]\n"
            "示例：\n"
            "• /inst_budget demo inst_xxx fixed 200（固定本金200U，不复利）\n"
            "• /inst_budget demo inst_xxx equity 500（复利，封顶500U）\n"
            "• /inst_budget demo inst_xxx equity（恢复全账户复利）"
        )
        if len(args) < 2:
            return usage, _main_menu_markup()
        idx = 0
        if args[0].lower() in ("demo", "live"):
            env: Environment = "live" if args[0].lower() == "live" else "demo"
            idx = 1
        else:
            env = "demo"
        if len(args) <= idx + 1:
            return usage, _main_menu_markup()
        inst_id = args[idx]
        raw_mode = args[idx + 1].lower()
        if raw_mode in ("fixed", "fixed_budget"):
            s_mode: Literal["account_equity", "fixed_budget"] = "fixed_budget"
        elif raw_mode in ("eq", "equity", "account_equity"):
            s_mode = "account_equity"
        else:
            return usage, _main_menu_markup()
        raw_amt = args[idx + 2] if len(args) > idx + 2 else None
        budget_val: str | None = (
            None if (raw_amt is None or raw_amt.lower() in ("none", "0", "clear", "off")) else raw_amt
        )
        return await self._apply_instance_budget(env, inst_id, s_mode, budget_val)

    async def _render_signal_params_menu(self, channel_id: str) -> tuple[str, dict[str, object]]:
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        item = await asyncio.to_thread(self.signal_follower.get_channel, channel_id)
        if item is None:
            return (
                f"❌ 信号频道不存在：{channel_id}",
                {"inline_keyboard": [[{"text": "📡 返回信号列表", "callback_data": "cmd:signals"}]]},
            )
        b_mode = str(item.get("sizing_mode") or "account_equity")
        b_val = item.get("budget_usdt")
        if b_mode == "fixed_budget" and b_val:
            budget_desc = f"固定本金 {b_val} U（不复利）"
        elif b_val:
            budget_desc = f"动态复利（封顶 {b_val} U）"
        else:
            budget_desc = "全账户总权益复利"
        skip_lev = item.get("skip_leverage_above")
        cap_lev = item.get("max_leverage_cap")
        syms = item.get("allowed_symbols")
        sym_desc = ",".join(str(s).replace("-USDT-SWAP", "") for s in syms) if isinstance(syms, list) and syms else "全部"
        snap_on = bool(item.get("snapshot_close_fallback", True))
        add_flat = bool(item.get("enter_on_add_if_flat", False))
        text = (
            f"⚙️ 信号频道参数设置：{item.get('name') or channel_id} ({channel_id})\n"
            f"• 环境：{_env_badge(str(item.get('env') or 'demo'))}\n"
            f"• 本金模式：{budget_desc}\n"
            f"• 首单 / 上限：{item.get('initial_margin_pct', '50')}% / {item.get('max_margin_pct', '90')}%\n"
            f"• 杠杆跳过：{f'>{skip_lev}x 跳过' if skip_lev else '不跳过'} ｜ 降杠杆上限：{f'≤{cap_lev}x' if cap_lev else '不限制'}\n"
            f"• 兜底止损：{item.get('stop_loss_pct', '5.0')}% ｜ 币种：{sym_desc}\n"
            f"• 快照兜底平仓：{'开启' if snap_on else '关闭'} ｜ 半途加仓追单：{'开启' if add_flat else '关闭'}\n\n"
            f"点击快捷按钮立即生效，或发送精确命令：\n"
            f"/sig_set {channel_id} mode=fixed budget=200 init=50 max=90 skip_lev=20 sl=5"
        )
        keyboard: list[list[dict[str, str]]] = [
            [
                {"text": "固定100U", "callback_data": f"spset:{channel_id}:f:100"},
                {"text": "固定200U", "callback_data": f"spset:{channel_id}:f:200"},
                {"text": "固定500U", "callback_data": f"spset:{channel_id}:f:500"},
                {"text": "固定1000U", "callback_data": f"spset:{channel_id}:f:1000"},
            ],
            [{"text": "📈 全账户复利（不设本金上限）", "callback_data": f"spset:{channel_id}:eq:0"}],
            [
                {"text": ">10x跳过", "callback_data": f"spset:{channel_id}:skip:10"},
                {"text": ">20x跳过", "callback_data": f"spset:{channel_id}:skip:20"},
                {"text": ">30x跳过", "callback_data": f"spset:{channel_id}:skip:30"},
                {"text": "不限杠杆", "callback_data": f"spset:{channel_id}:skip:0"},
            ],
            [
                {"text": "首单25%/上限50%", "callback_data": f"spset:{channel_id}:ratio:25-50"},
                {"text": "30%/60%", "callback_data": f"spset:{channel_id}:ratio:30-60"},
                {"text": "50%/90%", "callback_data": f"spset:{channel_id}:ratio:50-90"},
            ],
            [
                {"text": f"快照兜底：{'开→关' if snap_on else '关→开'}", "callback_data": f"spset:{channel_id}:snap:toggle"},
                {"text": f"半途追单：{'开→关' if add_flat else '关→开'}", "callback_data": f"spset:{channel_id}:addflat:toggle"},
            ],
            [
                {"text": "📡 返回频道", "callback_data": "cmd:signals"},
                {"text": "🏠 主菜单", "callback_data": "cmd:menu"},
            ],
        ]
        return text, {"inline_keyboard": keyboard}

    async def _apply_signal_quick_param(
        self,
        channel_id: str,
        field: str,
        val: str,
    ) -> tuple[str, dict[str, object]]:
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        current = await asyncio.to_thread(self.signal_follower.get_channel_config, channel_id)
        if current is None:
            return (f"❌ 信号频道不存在：{channel_id}", _main_menu_markup())
        patch: dict[str, object] = {}
        if field == "f":
            patch = {"sizing_mode": "fixed_budget", "budget_usdt": val}
        elif field == "eq":
            patch = {"sizing_mode": "account_equity", "budget_usdt": None}
        elif field == "skip":
            patch = {"skip_leverage_above": None if val in ("0", "none") else val}
        elif field == "ratio" and "-" in val:
            init_p, max_p = val.split("-", 1)
            patch = {"initial_margin_pct": init_p, "max_margin_pct": max_p}
        elif field == "snap":
            patch = {"snapshot_close_fallback": not current.snapshot_close_fallback}
        elif field == "addflat":
            patch = {"enter_on_add_if_flat": not current.enter_on_add_if_flat}
        else:
            return (f"❌ 未支持的快捷参数：{field}={val}", _main_menu_markup())
        try:
            await asyncio.to_thread(self.signal_follower.update_channel, channel_id, patch)
        except Exception as exc:
            return (
                f"❌ 参数更新失败（{channel_id}）：{exc}",
                {"inline_keyboard": [[{"text": "⚙️ 返回参数面板", "callback_data": f"sp:{channel_id}"}]]},
            )
        text, markup = await self._render_signal_params_menu(channel_id)
        return f"✅ 参数已更新！\n\n{text}", markup

    async def _handle_sig_set_cmd(self, args: list[str]) -> tuple[str, dict[str, object]]:
        usage = (
            "⚙️ 用法说明：\n"
            "/sig_set <频道ID> key=value ...\n"
            "可用参数：\n"
            "• mode=fixed|equity（固定本金/动态复利）\n"
            "• budget=200|none（本金预算U，非名义仓位）\n"
            "• init=50 · max=90（首单%/累计上限%）\n"
            "• skip_lev=20|none（超过此杠杆跳过开加仓）\n"
            "• cap_lev=20|none（降杠杆上限）\n"
            "• sl=5（兜底硬止损%） · slip=50|none（滑点bps）\n"
            "• poll=10（轮询秒） · symbols=BTC,ETH|all\n"
            "• snapshot=on|off · add_if_flat=on|off · follow_lev=on|off · fallback_lev=10\n"
            "示例：\n"
            "/sig_set heyue151 mode=fixed budget=200 init=30 max=60 skip_lev=20 sl=4"
        )
        if self.signal_follower is None:
            return ("当前未启用信号跟单模块。", _main_menu_markup())
        if len(args) < 2:
            return usage, _main_menu_markup()
        channel_id = args[0].strip().lower()
        patch: dict[str, object] = {}

        def _parse_flag(raw: str) -> bool:
            low = raw.lower()
            if low in ("on", "true", "1", "yes"):
                return True
            if low in ("off", "false", "0", "no"):
                return False
            raise ValueError(f"布尔值无效：{raw}（请使用 on 或 off）")

        def _nullable(raw: str) -> str | None:
            return None if raw.lower() in ("none", "0", "off", "clear", "null") else raw

        try:
            for token in args[1:]:
                norm_tok = token.replace("＝", "=")
                if "=" not in norm_tok:
                    raise ValueError(f"参数格式错误：{token}（应为 key=value）")
                k, v = norm_tok.split("=", 1)
                key = k.strip().lower()
                val = v.strip()
                if key == "mode":
                    vl = val.lower()
                    if vl in ("fixed", "fixed_budget"):
                        patch["sizing_mode"] = "fixed_budget"
                    elif vl in ("eq", "equity", "account_equity"):
                        patch["sizing_mode"] = "account_equity"
                    else:
                        raise ValueError(f"mode 仅支持 fixed 或 equity，收到：{val}")
                elif key == "budget":
                    patch["budget_usdt"] = _nullable(val)
                elif key == "init":
                    patch["initial_margin_pct"] = val
                elif key == "max":
                    patch["max_margin_pct"] = val
                elif key == "skip_lev":
                    patch["skip_leverage_above"] = _nullable(val)
                elif key == "cap_lev":
                    patch["max_leverage_cap"] = _nullable(val)
                elif key == "sl":
                    patch["stop_loss_pct"] = val
                elif key == "slip":
                    patch["max_slippage_bps"] = _nullable(val)
                elif key == "poll":
                    patch["poll_interval_seconds"] = int(val)
                elif key == "fallback_lev":
                    patch["fallback_leverage"] = val
                elif key == "follow_lev":
                    patch["follow_leverage"] = _parse_flag(val)
                elif key == "snapshot":
                    patch["snapshot_close_fallback"] = _parse_flag(val)
                elif key == "add_if_flat":
                    patch["enter_on_add_if_flat"] = _parse_flag(val)
                elif key == "symbols":
                    if val.lower() in ("all", "none", "*"):
                        patch["allowed_symbols"] = []
                    else:
                        syms: list[str] = []
                        for part in val.replace("，", ",").split(","):
                            tok = part.strip().upper()
                            if not tok:
                                continue
                            if not tok.endswith("USDT") and not tok.endswith("-USDT-SWAP"):
                                tok = f"{tok}-USDT-SWAP"
                            syms.append(tok)
                        patch["allowed_symbols"] = syms
                else:
                    raise ValueError(f"不支持的参数名：{key}")
            await asyncio.to_thread(self.signal_follower.update_channel, channel_id, patch)
        except Exception as exc:
            return (
                f"❌ 参数设置失败：{exc}\n\n{usage}",
                {"inline_keyboard": [[{"text": "⚙️ 打开参数面板", "callback_data": f"sp:{channel_id}"}, {"text": "📡 返回频道", "callback_data": "cmd:signals"}]]},
            )
        text, markup = await self._render_signal_params_menu(channel_id)
        return f"✅ 已保存 {channel_id} 新参数！\n\n{text}", markup
