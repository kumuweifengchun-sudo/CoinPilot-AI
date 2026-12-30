"""多频道 Telegram 公开信号解析、自动跟单状态机、REST API 与 Bot 指令离线回归测试。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import time

from fastapi.testclient import TestClient
import pytest

from coinpilot_ai.server.app import create_app
from coinpilot_ai.server.config import ServerConfig
from coinpilot_ai.server.execution import ExecutionEngine
from coinpilot_ai.server.signal_follower import SignalChannelConfig, SignalFollowerManager
from coinpilot_ai.server.syncer import MarketSyncer
from coinpilot_ai.server.telegram_bot import TelegramBotController
from coinpilot_ai.server.tg_signals import (
    RawChannelMessage,
    normalize_channel_username,
    parse_channel_message,
    parse_public_channel_html,
    resolve_okx_instrument,
)
from tests.server.test_execution_engine import FakeOkxPrivateBroker, FakePublicClient, SWAP_SPEC
from tests.server.test_server_api import _MemoryStore

TOKEN = "test-signal-token-123456"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}

ETH_SPEC: dict[str, object] = {
    "instId": "ETH-USDT-SWAP",
    "state": "live",
    "ctType": "linear",
    "settleCcy": "USDT",
    "ctVal": "0.1",
    "ctMult": "1",
    "ctValCcy": "ETH",
    "lotSz": "1",
    "minSz": "1",
    "tickSz": "0.01",
}

SOL_SPEC: dict[str, object] = {
    "instId": "SOL-USDT-SWAP",
    "state": "live",
    "ctType": "linear",
    "settleCcy": "USDT",
    "ctVal": "1",
    "ctMult": "1",
    "ctValCcy": "SOL",
    "lotSz": "1",
    "minSz": "1",
    "tickSz": "0.01",
}


def _iso_now(offset_seconds: int = 0) -> str:
    return datetime.fromtimestamp(time.time() + offset_seconds, tz=timezone.utc).isoformat()


def _wrap_tg_html(channel: str, items: list[tuple[int, str, str, bool]]) -> str:
    """构造贴近 https://t.me/s/<channel> 结构的最小 HTML 卡片列表。"""
    parts: list[str] = ["<html><body>"]
    for msg_id, text, dt_iso, forwarded in items:
        html_text = text.replace("\n", "<br/>")
        fwd_html = '<div class="tgme_widget_message_forwarded_from">Forwarded from</div>' if forwarded else ""
        parts.append(
            f'<div class="tgme_widget_message_wrap">'
            f'<div class="tgme_widget_message text_not_supported_wrap" data-post="{channel}/{msg_id}">'
            f'{fwd_html}'
            f'<div class="tgme_widget_message_text js-message_text" dir="auto">{html_text}</div>'
            f'<span class="tgme_widget_message_meta"><time datetime="{dt_iso}"></time></span>'
            f'</div></div>'
        )
    parts.append("</body></html>")
    return "\n".join(parts)


def _aoying_open_text(symbol: str = "BTCUSDT", side: str = "做多", lev: str = "20x", qty: str = "10") -> str:
    return (
        "【熬鹰币安实盘】\n\n"
        "🚀 注意，大佬新开仓\n"
        f"【币种】：{symbol} 永续 | 全仓 | {lev}\n"
        f"【方向】：{side} 🟩\n"
        f"【现仓位】：{qty} BTC\n"
        "【开仓均价】：50000.00 USDT\n"
        "【当前价格】：50000.00 USDT\n"
        "【已实现盈亏】：0.00 USDT币圈400+博主实时转发\n"
        "1.华尔街聚合\nhttps://discord.gg/test"
    )


def _aoying_add_text(
    symbol: str = "BTCUSDT",
    side: str = "做多",
    lev: str = "20x",
    prev_qty: str = "10",
    now_qty: str = "20",
) -> str:
    return (
        "【熬鹰币安实盘】\n\n"
        "📈 注意，大佬加仓了\n"
        f"【币种】：{symbol} 永续 | 全仓 | {lev}\n"
        f"【方向】：{side} 🟩\n"
        f"【原仓位】：{prev_qty} BTC\n"
        f"【现仓位】：{now_qty} BTC\n"
        "【开仓均价】：50000.00 USDT\n"
        "【当前价格】：50000.00 USDT\n"
        "【已实现盈亏】：0.00 USDT币圈400+博主实时转发\n"
        "1.华尔街聚合"
    )


def _aoying_reduce_text(
    symbol: str = "BTCUSDT",
    side: str = "做多",
    lev: str = "20x",
    prev_qty: str = "20",
    now_qty: str = "10",
) -> str:
    return (
        "【熬鹰币安实盘】\n\n"
        "📉 注意，大佬减仓了\n"
        f"【币种】：{symbol} 永续 | 全仓 | {lev}\n"
        f"【方向】：{side} 🟩\n"
        f"【原仓位】：{prev_qty} BTC\n"
        f"【现仓位】：{now_qty} BTC\n"
        "【开仓均价】：50000.00 USDT\n"
        "【当前价格】：51000.00 USDT"
    )


def _aoying_close_text(symbol: str = "BTCUSDT", side: str = "做多", lev: str = "20x", qty: str = "10") -> str:
    return (
        "【熬鹰币安实盘】\n\n"
        "🚨 已平仓提醒\n"
        f"【币种】：{symbol} 永续 | 全仓 | {lev}\n"
        f"【方向】：{side} 🟩\n"
        f"【平仓数量】：{qty} BTC\n"
        "【开仓均价】：50000.00 USDT\n"
        "【当前价格】：51500.00 USDT"
    )


def _make_setup() -> tuple[_MemoryStore, ExecutionEngine, FakeOkxPrivateBroker, FakeOkxPrivateBroker, ServerConfig]:
    store = _MemoryStore()
    store.upsert_instruments([SWAP_SPEC, ETH_SPEC, SOL_SPEC])
    cfg = ServerConfig(
        database_url="postgresql://mock/mock",
        api_token=TOKEN,
        sync_enabled=False,
        execution_enabled=False,
        signal_follow_enabled=False,
    )
    demo_broker = FakeOkxPrivateBroker("demo", pos_mode="net_mode", equity="10000", price="50000.0")
    live_broker = FakeOkxPrivateBroker("live", pos_mode="net_mode", equity="20000", price="50000.0")
    engine = ExecutionEngine(
        store,
        FakePublicClient([]),
        cfg,
        private_clients={"demo": demo_broker, "live": live_broker},
    )
    return store, engine, demo_broker, live_broker, cfg


def test_parse_heyue151_html_and_forwarded_flag() -> None:
    assert normalize_channel_username("https://t.me/heyue151") == "heyue151"
    assert normalize_channel_username("https://t.me/s/Heyue151?before=100") == "heyue151"

    html = _wrap_tg_html(
        "heyue151",
        [
            (3288, _aoying_add_text(prev_qty="154.33", now_qty="297.22", lev="10x", side="做空"), _iso_now(-10), False),
            (3290, _aoying_open_text(symbol="BTCUSDT"), _iso_now(-5), True),
        ],
    )
    msgs = parse_public_channel_html("heyue151", html)
    assert [m.message_id for m in msgs] == [3288, 3290]

    res_add = parse_channel_message(msgs[0])
    assert len(res_add.signals) == 1
    sig = res_add.signals[0]
    assert sig.account == "熬鹰币安实盘"
    assert sig.event == "add"
    assert sig.raw_symbol == "BTCUSDT"
    assert sig.side == "short"
    assert sig.leverage == Decimal("10")
    assert sig.prev_qty == Decimal("154.33")
    assert sig.qty == Decimal("297.22")
    assert sig.realized_pnl == Decimal("0.00")

    assert parse_channel_message(msgs[1], ignore_forwarded=True).signals == ()
    assert len(parse_channel_message(msgs[1], ignore_forwarded=False).signals) == 1
    assert resolve_okx_instrument("BTCUSDT", {"BTC-USDT-SWAP", "ETH-USDT-SWAP"}) == "BTC-USDT-SWAP"


def test_baseline_watermark_and_symbol_account_filtering() -> None:
    store, engine, demo, _live, cfg = _make_setup()
    pages: dict[str, str] = {
        "heyue151": _wrap_tg_html(
            "heyue151",
            [(100, _aoying_open_text("BTCUSDT", lev="50x"), _iso_now(-5), False)],
        )
    }

    async def fake_fetch(ch: str) -> str:
        return pages[ch]

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()

        # 首次轮询仅建立基线，绝不重放 #100
        first = await mgr.poll_channel("heyue151")
        assert first["initialized"] is True
        assert first["baseline_message_id"] == 100
        assert demo.orders == {}

        # 新消息：山寨币 SOLUSDT 与其他账号均应跳过
        other_acc = _aoying_open_text("ETHUSDT").replace("【熬鹰币安实盘】", "【予与实盘】")
        pages["heyue151"] = _wrap_tg_html(
            "heyue151",
            [
                (100, _aoying_open_text("BTCUSDT", lev="50x"), _iso_now(-5), False),
                (101, _aoying_open_text("SOLUSDT", lev="20x"), _iso_now(-2), False),
                (102, other_acc, _iso_now(-1), False),
            ],
        )
        second = await mgr.poll_channel("heyue151")
        assert second["new_messages"] == 2
        statuses = [r["status"] for r in second["results"]]  # type: ignore[index]
        assert statuses == ["skipped_symbol_filter", "skipped_account"]
        assert demo.orders == {}

        # 相同游标重复轮询幂等无新增
        third = await mgr.poll_channel("heyue151")
        assert third["new_messages"] == 0

    asyncio.run(run())


def test_open_50pct_any_leverage_add_reduce_close_and_unified_stop() -> None:
    store, engine, demo, _live, cfg = _make_setup()
    pages: dict[str, str] = {
        "heyue151": _wrap_tg_html(
            "heyue151",
            [(200, _aoying_open_text("BTCUSDT", lev="20x", qty="5"), _iso_now(-20), False)],
        )
    }

    async def fake_fetch(ch: str) -> str:
        return pages[ch]

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()
        await mgr.poll_channel("heyue151")

        # 1. 半途 ADD 且本地空仓，默认不追单
        pages["heyue151"] = _wrap_tg_html(
            "heyue151",
            [(201, _aoying_add_text("BTCUSDT", lev="20x", prev_qty="5", now_qty="10"), _iso_now(-2), False)],
        )
        r_mid = await mgr.poll_channel("heyue151")
        assert r_mid["results"][0]["status"] == "skipped_no_base_position"  # type: ignore[index]
        assert demo.orders == {}

        # 2. 全新 OPEN 20x：10000 U * 50% * 20x = 100,000 U -> 200 张（每张 0.01 BTC * 50000 = 500 U）
        pages["heyue151"] = _wrap_tg_html(
            "heyue151",
            [(202, _aoying_open_text("BTCUSDT", lev="20x", qty="10"), _iso_now(-1), False)],
        )
        r_open = await mgr.poll_channel("heyue151")
        assert r_open["results"][0]["status"] == "filled"  # type: ignore[index]
        assert ("BTC-USDT-SWAP", "20", "cross", None) in demo.leverages_set
        assert demo.positions[("BTC-USDT-SWAP", "cross", "net")] == Decimal("200")
        assert len(demo.algos) == 1
        open_algo = next(iter(demo.algos.values()))
        # 20x 杠杆下动态收紧硬止损为 min(5.0%, 80%/20) = 4.0% -> 48000.0
        assert open_algo["slTriggerPx"] == "48000.0"

        # 3. 源仓位加倍 10 -> 20：受 max_margin_pct=90% 限制，总目标 180,000 U，新增 80,000 U -> 160 张
        pages["heyue151"] = _wrap_tg_html(
            "heyue151",
            [(203, _aoying_add_text("BTCUSDT", lev="20x", prev_qty="10", now_qty="20"), _iso_now(-1), False)],
        )
        r_add = await mgr.poll_channel("heyue151")
        assert r_add["results"][0]["status"] == "filled"  # type: ignore[index]
        assert demo.positions[("BTC-USDT-SWAP", "cross", "net")] == Decimal("360")
        # 必须仅保留一份覆盖 360 张总仓位的统一硬止损
        assert len(demo.algos) == 1
        unified_algo = next(iter(demo.algos.values()))
        assert unified_algo["sz"] == "360"

        # 4. 减仓一半 20 -> 10：平掉 180 张，剩余 180 张并重新挂保护止损
        pages["heyue151"] = _wrap_tg_html(
            "heyue151",
            [(204, _aoying_reduce_text("BTCUSDT", lev="20x", prev_qty="20", now_qty="10"), _iso_now(-1), False)],
        )
        r_red = await mgr.poll_channel("heyue151")
        assert r_red["results"][0]["status"] == "filled"  # type: ignore[index]
        assert demo.positions[("BTC-USDT-SWAP", "cross", "net")] == Decimal("180")
        assert len(demo.algos) == 1
        assert next(iter(demo.algos.values()))["sz"] == "180"

        # 5. 全平：清仓且撤除保护单、清空本地追踪镜像
        pages["heyue151"] = _wrap_tg_html(
            "heyue151",
            [(205, _aoying_close_text("BTCUSDT", lev="20x", qty="10"), _iso_now(-1), False)],
        )
        r_close = await mgr.poll_channel("heyue151")
        assert r_close["results"][0]["status"] == "filled"  # type: ignore[index]
        assert ("BTC-USDT-SWAP", "cross", "net") not in demo.positions
        assert demo.algos == {}
        assert mgr.list_positions("demo") == []

    asyncio.run(run())


def test_high_leverage_50x_and_kill_switch_isolation() -> None:
    store, engine, demo, live, cfg = _make_setup()
    pages: dict[str, str] = {
        "heyue151": _wrap_tg_html("heyue151", [(1, _aoying_open_text("BTCUSDT", lev="50x"), _iso_now(-20), False)]),
        "chan2": _wrap_tg_html("chan2", [(1, _aoying_open_text("BTCUSDT", lev="50x"), _iso_now(-20), False)]),
    }

    async def fake_fetch(ch: str) -> str:
        return pages[ch]

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()
        mgr.upsert_channel({
            "channel_id": "chan2",
            "channel": "https://t.me/chan2",
            "name": "二号频道 LIVE",
            "env": "live",
            "allowed_symbols": [],  # 空列表允许全部品种
        })
        await mgr.poll_channel("heyue151")
        await mgr.poll_channel("chan2")

        # 激活 demo 急停并暂停 demo 频道，live 不受影响
        await engine.trigger_kill_switch("demo", True, reason="测试急停")
        paused = await mgr.pause_env_channels("demo", "测试急停")
        assert paused == ["heyue151"]

        pages["chan2"] = _wrap_tg_html("chan2", [(2, _aoying_open_text("BTCUSDT", lev="50x"), _iso_now(-1), False)])
        r_live = await mgr.poll_channel("chan2")
        assert r_live["results"][0]["status"] == "filled"  # type: ignore[index]
        assert ("BTC-USDT-SWAP", "50", "cross", None) in live.leverages_set
        assert demo.orders == {}

    asyncio.run(run())


def test_api_routes_and_telegram_bot_signals_command() -> None:
    store, _engine, demo, live, cfg = _make_setup()
    sample_html = _wrap_tg_html(
        "heyue151",
        [(3288, _aoying_add_text("BTCUSDT", side="做空", lev="10x", prev_qty="154.33", now_qty="297.22"), _iso_now(-5), False)],
    )

    async def fake_fetch(_ch: str) -> str:
        return sample_html

    app = create_app(
        cfg,
        store=store,
        okx=FakePublicClient([]),
        private_clients={"demo": demo, "live": live},
        enable_telegram_bot=False,
        signal_fetcher=fake_fetch,
    )
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["signal_follower"]["channels_total"] == 1

        # 默认频道 heyue151 已初始化为 demo + BTC/ETH + 50% + 不限杠杆
        listed = client.get("/api/v1/signals/channels", headers=HEADERS).json()
        ch = listed["items"][0]
        assert ch["channel_id"] == "heyue151"
        assert ch["env"] == "demo"
        assert ch["allowed_symbols"] == ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
        assert ch["initial_margin_pct"] == "50"
        assert ch["max_leverage_cap"] is None

        # dry_run 预览不修改游标、不下单
        dry = client.post("/api/v1/signals/channels/heyue151/poll?dry_run=true", headers=HEADERS).json()
        assert dry["dry_run"] is True
        assert dry["signals"][0]["resolved_instrument"] == "BTC-USDT-SWAP"
        assert dry["signals"][0]["matched_filters"] is True
        assert demo.orders == {}

        # 新增第二个频道、局部更新、删除
        created = client.post(
            "/api/v1/signals/channels",
            headers=HEADERS,
            json={
                "channel": "https://t.me/second_channel",
                "name": "第二信号源",
                "env": "demo",
                "allowed_symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
                "initial_margin_pct": "30",
            },
        )
        assert created.status_code == 200
        patched = client.put(
            "/api/v1/signals/channels/second_channel",
            headers=HEADERS,
            json={"patch": {"enabled": False, "max_leverage_cap": "25"}},
        ).json()
        assert patched["item"]["enabled"] is False
        assert patched["item"]["max_leverage_cap"] == "25"

        # 触发 demo 急停自动暂停 heyue151
        ks = client.post("/api/v1/execution/demo/kill-switch", headers=HEADERS, json={"active": True, "reason": "演练"}).json()
        assert "heyue151" in ks["paused_signal_channels"]

        deleted = client.delete("/api/v1/signals/channels/second_channel", headers=HEADERS)
        assert deleted.status_code == 200

        events = client.get("/api/v1/signals/events", headers=HEADERS)
        assert events.status_code == 200

    # Telegram Bot /signals 与 toggle 回调测试
    mgr = SignalFollowerManager(store, _engine, cfg, fetcher=fake_fetch)
    syncer = MarketSyncer(store, FakePublicClient([]), cfg)
    bot = TelegramBotController(_engine, syncer, enabled=True, bot_token="fake", chat_id="12345", signal_follower=mgr)

    async def test_bot() -> None:
        reply = await bot.handle_update({"message": {"chat": {"id": 12345}, "text": "/signals"}})
        assert reply is not None
        assert "heyue151" in reply[0]
        toggled = await bot.handle_update({"callback_query": {"id": "cb1", "data": "sig:toggle:heyue151", "message": {"chat": {"id": 12345}}}})
        assert toggled is not None
        assert "已启用" in toggled[0]

    asyncio.run(test_bot())


def test_skip_leverage_above_and_dynamic_stop_tightening() -> None:
    store, engine, demo, _live, cfg = _make_setup()
    pages: dict[str, str] = {
        "heyue151": _wrap_tg_html("heyue151", [(1, _aoying_open_text("BTCUSDT", lev="10x"), _iso_now(-20), False)]),
    }

    async def fake_fetch(ch: str) -> str:
        return pages[ch]

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()
        mgr.update_channel("heyue151", {"skip_leverage_above": "20"})
        await mgr.poll_channel("heyue151")

        # 50x 开仓超过 20x 阈值应跳过
        pages["heyue151"] = _wrap_tg_html("heyue151", [(2, _aoying_open_text("BTCUSDT", lev="50x"), _iso_now(-1), False)])
        r_high = await mgr.poll_channel("heyue151")
        assert r_high["results"][0]["status"] == "skipped_high_leverage"  # type: ignore[index]
        assert demo.orders == {}

        # 10x 正常开仓，止损维持 5% -> 47500.0
        pages["heyue151"] = _wrap_tg_html("heyue151", [(3, _aoying_open_text("BTCUSDT", lev="10x", qty="10"), _iso_now(-1), False)])
        r_ok = await mgr.poll_channel("heyue151")
        assert r_ok["results"][0]["status"] == "filled"  # type: ignore[index]
        assert next(iter(demo.algos.values()))["slTriggerPx"] == "47500.0"

        # 50x 加仓同样跳过
        pages["heyue151"] = _wrap_tg_html("heyue151", [(4, _aoying_add_text("BTCUSDT", lev="50x", prev_qty="10", now_qty="20"), _iso_now(-1), False)])
        r_add_skip = await mgr.poll_channel("heyue151")
        assert r_add_skip["results"][0]["status"] == "skipped_high_leverage"  # type: ignore[index]

        # 50x 平仓必须放行不被跳过
        pages["heyue151"] = _wrap_tg_html("heyue151", [(5, _aoying_close_text("BTCUSDT", lev="50x", qty="10"), _iso_now(-1), False)])
        r_close = await mgr.poll_channel("heyue151")
        assert r_close["results"][0]["status"] == "filled"  # type: ignore[index]
        assert mgr.list_positions("demo") == []

        # 高倍杠杆（未设 skip_leverage_above）自动收紧兜底止损至 80%/50 = 1.6% -> 49200.0
        mgr.update_channel("heyue151", {"skip_leverage_above": None, "stop_loss_pct": "5.0"})
        pages["heyue151"] = _wrap_tg_html("heyue151", [(6, _aoying_open_text("BTCUSDT", lev="50x", qty="1"), _iso_now(-1), False)])
        r_50 = await mgr.poll_channel("heyue151")
        assert r_50["results"][0]["status"] == "filled"  # type: ignore[index]
        assert next(iter(demo.algos.values()))["slTriggerPx"] == "49200.0"

    asyncio.run(run())


def test_reconcile_isolated_close_and_manual_intervention() -> None:
    store, engine, demo, _live, cfg = _make_setup()
    pages: dict[str, str] = {
        "heyue151": _wrap_tg_html("heyue151", [(10, _aoying_open_text("BTCUSDT", lev="10x", qty="5"), _iso_now(-20), False)]),
    }

    async def fake_fetch(ch: str) -> str:
        return pages[ch]

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()
        await mgr.poll_channel("heyue151")

        # 1. 开仓 100 张（10000*50%*10/500 = 100 张）
        pages["heyue151"] = _wrap_tg_html("heyue151", [(11, _aoying_open_text("BTCUSDT", lev="10x", qty="10"), _iso_now(-1), False)])
        await mgr.poll_channel("heyue151")
        assert demo.positions[("BTC-USDT-SWAP", "cross", "net")] == Decimal("100")
        assert len(demo.algos) == 1

        # 2. 用户手动加了 50 张同向单（共 150 张），随后熬鹰平仓：只应平掉追踪的 100 张，保留手动 50 张！
        demo.positions[("BTC-USDT-SWAP", "cross", "net")] = Decimal("150")
        pages["heyue151"] = _wrap_tg_html("heyue151", [(12, _aoying_close_text("BTCUSDT", lev="10x", qty="10"), _iso_now(-1), False)])
        r_close = await mgr.poll_channel("heyue151")
        assert r_close["results"][0]["status"] == "filled"  # type: ignore[index]
        assert demo.positions[("BTC-USDT-SWAP", "cross", "net")] == Decimal("50")
        assert mgr.list_positions("demo") == []

        # 3. 再次跟单开仓 100 张 -> 用户手动减仓到 60 张 -> 定时对账自动同步 local_size 与止损单张数
        demo.positions.clear()
        pages["heyue151"] = _wrap_tg_html("heyue151", [(13, _aoying_open_text("BTCUSDT", lev="10x", qty="10"), _iso_now(-1), False)])
        await mgr.poll_channel("heyue151")
        demo.positions[("BTC-USDT-SWAP", "cross", "net")] = Decimal("60")
        rec1 = await mgr.reconcile_positions("demo")
        assert rec1["adjusted"] == 1
        assert mgr.list_positions("demo")[0]["local_size"] == "60"
        assert next(iter(demo.algos.values()))["sz"] == "60"

        # 4. 用户手动全平 -> 定时对账立即撤销残留保护单并注销镜像
        demo.positions.clear()
        rec2 = await mgr.reconcile_positions("demo")
        assert rec2["cleared"] == 1
        assert demo.algos == {}
        assert mgr.list_positions("demo") == []

    asyncio.run(run())


def test_unparsed_alert_snapshot_fallback_and_bot_batch_controls() -> None:
    store, engine, demo, _live, cfg = _make_setup()
    pages: dict[str, str] = {
        "heyue151": _wrap_tg_html("heyue151", [(20, _aoying_open_text("BTCUSDT", lev="10x", qty="5"), _iso_now(-20), False)]),
    }

    async def fake_fetch(ch: str) -> str:
        return pages[ch]

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()
        await mgr.poll_channel("heyue151")

        # 1. 开仓 100 张 BTC 做多
        pages["heyue151"] = _wrap_tg_html("heyue151", [(21, _aoying_open_text("BTCUSDT", lev="10x", qty="10"), _iso_now(-1), False)])
        await mgr.poll_channel("heyue151")
        assert len(mgr.list_positions("demo")) == 1

        # 2. 对方改了文案导致未识别，发出疑似交易告警
        weird_msg = "【全新改版实盘】刚刚 BTCUSDT 永续 全部平仓完毕！"
        pages["heyue151"] = _wrap_tg_html("heyue151", [(22, weird_msg, _iso_now(-1), False)])
        r_weird = await mgr.poll_channel("heyue151")
        assert r_weird["results"][0]["status"] == "unparsed_trade_message"  # type: ignore[index]

        # 3. 随后收到完整持仓快照（当前无持仓），触发兜底自动平仓！
        empty_snap = "【熬鹰币安实盘】\n\n熬鹰当前全部持仓\n【持仓数量】：0\n当前无持仓"
        pages["heyue151"] = _wrap_tg_html("heyue151", [(23, empty_snap, _iso_now(-1), False)])
        r_snap = await mgr.poll_channel("heyue151")
        assert r_snap["results"][0]["status"] == "snapshot_fallback_close"  # type: ignore[index]
        assert mgr.list_positions("demo") == []
        assert demo.positions == {}

        # 4. Telegram Bot 批量控制策略与跟单频道、环境切换二次确认
        syncer = MarketSyncer(store, FakePublicClient([]), cfg)
        bot = TelegramBotController(engine, syncer, enabled=True, bot_token="fake", chat_id="12345", signal_follower=mgr)
        mgr.upsert_channel({"channel_id": "chan2", "channel": "https://t.me/chan2", "env": "demo"})

        r_off = await bot.handle_update({"message": {"chat": {"id": 12345}, "text": "/sig_all_off"}})
        assert r_off is not None and "2 个信号跟单频道" in r_off[0]

        r_on = await bot.handle_update({"message": {"chat": {"id": 12345}, "text": "/sig_on heyue151"}})
        assert r_on is not None and "已开启" in r_on[0]

        r_ask_env = await bot.handle_update({"callback_query": {"id": "cb2", "data": "ask:sig_env:heyue151:live", "message": {"chat": {"id": 12345}}}})
        assert r_ask_env is not None and "二次确认" in r_ask_env[0]
        r_do_env = await bot.handle_update({"callback_query": {"id": "cb3", "data": "do:sig_env:heyue151:live", "message": {"chat": {"id": 12345}}}})
        assert r_do_env is not None and "LIVE" in r_do_env[0]
        assert mgr.get_channel_config("heyue151").env == "live"  # type: ignore[union-attr]

    asyncio.run(run())


def test_fixed_budget_usdt_principal_vs_account_equity_compounding() -> None:
    store, engine, demo, _live, cfg = _make_setup()
    pages: dict[str, str] = {
        "heyue151": _wrap_tg_html("heyue151", [(30, _aoying_open_text("BTCUSDT", lev="10x", qty="5"), _iso_now(-20), False)]),
    }

    async def fake_fetch(ch: str) -> str:
        return pages[ch]

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()

        # fixed_budget 模式下必须填写大于 0 的 budget_usdt
        with pytest.raises(ValueError, match="budget_usdt"):
            mgr.update_channel("heyue151", {"sizing_mode": "fixed_budget", "budget_usdt": None})

        # 账户总权益 10,000 U，但只给该频道 200 U 固定本金预算 @ 10x：
        # 首单 50% -> 200 * 50% * 10 = 1,000 U 名义仓位 -> 2 张（每张 0.01 * 50000 = 500 U）
        mgr.update_channel("heyue151", {"sizing_mode": "fixed_budget", "budget_usdt": "200"})
        await mgr.poll_channel("heyue151")
        pages["heyue151"] = _wrap_tg_html("heyue151", [(31, _aoying_open_text("BTCUSDT", lev="10x", qty="10"), _iso_now(-1), False)])
        r_open = await mgr.poll_channel("heyue151")
        assert r_open["results"][0]["status"] == "filled"  # type: ignore[index]
        assert demo.positions[("BTC-USDT-SWAP", "cross", "net")] == Decimal("2")

        # 账户权益翻倍到 20,000 U 后源仓位加倍 10 -> 20：
        # 累计上限严格锁死在 200 * 90% * 10 = 1,800 U -> 最多 3 张（新增 1 张），不随盈利放大！
        demo.equity = "20000"
        pages["heyue151"] = _wrap_tg_html("heyue151", [(32, _aoying_add_text("BTCUSDT", lev="10x", prev_qty="10", now_qty="20"), _iso_now(-1), False)])
        r_add = await mgr.poll_channel("heyue151")
        assert r_add["results"][0]["status"] == "filled"  # type: ignore[index]
        assert demo.positions[("BTC-USDT-SWAP", "cross", "net")] == Decimal("3")

        # 切回动态总权益复利（无预算封顶）并平仓重开 -> 按 20,000 * 50% * 10 = 100,000 U -> 200 张
        mgr.update_channel("heyue151", {"sizing_mode": "account_equity", "budget_usdt": None})
        pages["heyue151"] = _wrap_tg_html("heyue151", [(33, _aoying_close_text("BTCUSDT", lev="10x", qty="20"), _iso_now(-1), False)])
        await mgr.poll_channel("heyue151")
        pages["heyue151"] = _wrap_tg_html("heyue151", [(34, _aoying_open_text("BTCUSDT", lev="10x", qty="10"), _iso_now(-1), False)])
        r_reopen = await mgr.poll_channel("heyue151")
        assert r_reopen["results"][0]["status"] == "filled"  # type: ignore[index]
        assert demo.positions[("BTC-USDT-SWAP", "cross", "net")] == Decimal("200")

    asyncio.run(run())


def test_telegram_bot_parameter_editing_buttons_and_commands() -> None:
    store, engine, _demo, _live, cfg = _make_setup()

    async def fake_fetch(_ch: str) -> str:
        return ""

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()
        syncer = MarketSyncer(store, FakePublicClient([]), cfg)
        bot = TelegramBotController(engine, syncer, enabled=True, bot_token="fake", chat_id="12345", signal_follower=mgr)

        # 1. 创建规则策略实例并测试 /inst_budget 及快捷按钮
        from tests.server.test_execution_engine import SIMPLE_CROSS_STRATEGY
        created = await engine.create_instance("demo", name="测试策略", instrument="BTC-USDT-SWAP", strategy=SIMPLE_CROSS_STRATEGY)
        inst_id = str(created["instance_id"])

        r_menu = await bot.handle_update({"callback_query": {"id": "c1", "data": f"ib:demo:{inst_id}", "message": {"chat": {"id": 12345}}}})
        assert r_menu is not None and r_menu[1] is not None
        for row in r_menu[1]["inline_keyboard"]:  # type: ignore[index]
            for btn in row:
                assert len(btn["callback_data"].encode("utf-8")) <= 64

        r_set = await bot.handle_update({"callback_query": {"id": "c2", "data": f"ibset:demo:{inst_id}:fixed:200", "message": {"chat": {"id": 12345}}}})
        assert r_set is not None and "固定本金 200 U" in r_set[0]
        row_after = engine.get_instance("demo", inst_id)
        assert row_after is not None
        assert row_after["sizing_mode"] == "fixed_budget"
        assert row_after["budget_usdt"] == "200"

        r_cmd_eq = await bot.handle_update({"message": {"chat": {"id": 12345}, "text": f"/inst_budget demo {inst_id} equity"}})
        assert r_cmd_eq is not None and "全账户总权益复利" in r_cmd_eq[0]
        assert engine.get_instance("demo", inst_id)["budget_usdt"] is None  # type: ignore[index]

        # 2. 信号频道参数面板与快捷按钮（检查全部 callback_data <= 64 字节）
        sp_menu = await bot.handle_update({"callback_query": {"id": "c3", "data": "sp:heyue151", "message": {"chat": {"id": 12345}}}})
        assert sp_menu is not None and sp_menu[1] is not None
        for row in sp_menu[1]["inline_keyboard"]:  # type: ignore[index]
            for btn in row:
                assert len(btn["callback_data"].encode("utf-8")) <= 64

        await bot.handle_update({"callback_query": {"id": "c4", "data": "spset:heyue151:f:500", "message": {"chat": {"id": 12345}}}})
        await bot.handle_update({"callback_query": {"id": "c5", "data": "spset:heyue151:skip:20", "message": {"chat": {"id": 12345}}}})
        await bot.handle_update({"callback_query": {"id": "c6", "data": "spset:heyue151:ratio:30-60", "message": {"chat": {"id": 12345}}}})
        await bot.handle_update({"callback_query": {"id": "c7", "data": "spset:heyue151:snap:toggle", "message": {"chat": {"id": 12345}}}})
        cfg_now = mgr.get_channel_config("heyue151")
        assert cfg_now is not None
        assert cfg_now.sizing_mode == "fixed_budget"
        assert cfg_now.budget_usdt == Decimal("500")
        assert cfg_now.skip_leverage_above == Decimal("20")
        assert cfg_now.initial_margin_pct == Decimal("30")
        assert cfg_now.max_margin_pct == Decimal("60")
        assert cfg_now.snapshot_close_fallback is False

        # 3. 精确命令 /sig_set 一次修改多项参数
        r_sig_set = await bot.handle_update({
            "message": {
                "chat": {"id": 12345},
                "text": "/sig_set heyue151 mode=fixed budget=200 init=25 max=50 skip_lev=15 sl=4 symbols=BTC,ETH snapshot=on",
            }
        })
        assert r_sig_set is not None and "已保存 heyue151 新参数" in r_sig_set[0]
        cfg_final = mgr.get_channel_config("heyue151")
        assert cfg_final is not None
        assert cfg_final.budget_usdt == Decimal("200")
        assert cfg_final.initial_margin_pct == Decimal("25")
        assert cfg_final.max_margin_pct == Decimal("50")
        assert cfg_final.skip_leverage_above == Decimal("15")
        assert cfg_final.stop_loss_pct == Decimal("4")
        assert cfg_final.allowed_symbols == ("BTC-USDT-SWAP", "ETH-USDT-SWAP")
        assert cfg_final.snapshot_close_fallback is True

        # 未知键名返回清晰提示
        r_bad = await bot.handle_update({"message": {"chat": {"id": 12345}, "text": "/sig_set heyue151 foo=bar"}})
        assert r_bad is not None and "不支持的参数名" in r_bad[0]

    asyncio.run(run())


def test_sync_exchange_positions_adopts_updates_and_allows_tg_close() -> None:
    store, engine, demo, _live, cfg = _make_setup()
    pages: dict[str, str] = {
        "heyue151": _wrap_tg_html("heyue151", [(30, _aoying_open_text("BTCUSDT", lev="10x", qty="5"), _iso_now(-20), False)]),
    }

    async def fake_fetch(ch: str) -> str:
        return pages[ch]

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()
        await mgr.poll_channel("heyue151")

        # 1. 用户在交易所手动开仓 80 张 BTC-USDT-SWAP 多单，尚未被跟单追踪
        demo.positions[("BTC-USDT-SWAP", "cross", "net")] = Decimal("80")
        assert mgr.list_positions("demo") == []

        # 2. 点击同步交易所持仓 -> 纳管到 heyue151 频道
        res1 = await mgr.sync_exchange_positions("demo")
        assert res1["channel_id"] == "heyue151"
        assert res1["adopted"] == 1
        assert res1["updated"] == 0
        assert res1["cleared"] == 0
        tracked = mgr.list_positions("demo")
        assert len(tracked) == 1
        assert tracked[0]["instrument"] == "BTC-USDT-SWAP"
        assert tracked[0]["side"] == "long"
        assert tracked[0]["local_size"] == "80"
        assert tracked[0]["sync_source"] == "manual_sync"

        # 3. 用户手动加仓至 120 张 -> 再次同步更新追踪张数
        demo.positions[("BTC-USDT-SWAP", "cross", "net")] = Decimal("120")
        res2 = await mgr.sync_exchange_positions("demo", channel_id="heyue151")
        assert res2["adopted"] == 0
        assert res2["updated"] == 1
        assert mgr.list_positions("demo")[0]["local_size"] == "120"

        # 4. 随后 TG 频道发来平仓信号 -> 能自动平掉已同步的 120 张仓位
        pages["heyue151"] = _wrap_tg_html("heyue151", [(31, _aoying_close_text("BTCUSDT", lev="10x", qty="10"), _iso_now(-1), False)])
        r_close = await mgr.poll_channel("heyue151")
        assert r_close["results"][0]["status"] == "filled"  # type: ignore[index]
        assert demo.positions.get(("BTC-USDT-SWAP", "cross", "net"), Decimal(0)) == Decimal(0)
        assert mgr.list_positions("demo") == []

    asyncio.run(run())


def test_live_position_binding_between_signal_channel_strategy_and_none() -> None:
    store, engine, demo, _live, cfg = _make_setup()

    async def fake_fetch(_ch: str) -> str:
        return ""

    async def run() -> None:
        from tests.server.test_execution_engine import SIMPLE_CROSS_STRATEGY

        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()
        created = await engine.create_instance(
            "demo",
            name="BTC 4H趋势",
            instrument="BTC-USDT-SWAP",
            strategy=SIMPLE_CROSS_STRATEGY,
        )
        inst_id = str(created["instance_id"])

        # 交易所存在手动 BTC 多单
        demo.positions[("BTC-USDT-SWAP", "cross", "net")] = Decimal("50")

        # 1. 拉取交易所持仓：初始未跟随
        live1 = await mgr.list_live_exchange_positions("demo")
        items1 = live1["items"]
        assert isinstance(items1, list) and len(items1) == 1
        assert items1[0]["binding_kind"] == "none"

        # 2. 绑定到云端策略实例
        res_strat = await mgr.apply_position_bindings(
            "demo",
            [{"instrument": "BTC-USDT-SWAP", "side": "long", "target_kind": "strategy", "target_id": inst_id}],
        )
        assert res_strat["bound_strategy"] == 1
        inst_row = engine.get_instance("demo", inst_id)
        assert inst_row is not None and isinstance(inst_row["position"], dict)
        assert inst_row["position"]["size"] == "50"
        assert inst_row["position"]["direction"] == "long"

        live2 = await mgr.list_live_exchange_positions("demo")
        assert live2["items"][0]["binding_kind"] == "strategy"  # type: ignore[index]
        assert live2["items"][0]["binding_id"] == inst_id  # type: ignore[index]

        # 3. 切换归属到 TG 跟单频道 -> 自动解除原策略绑定，纳管到频道
        res_sig = await mgr.apply_position_bindings(
            "demo",
            [{"instrument": "BTC-USDT-SWAP", "side": "long", "target_kind": "signal", "target_id": "heyue151"}],
        )
        assert res_sig["bound_signal"] == 1
        assert engine.get_instance("demo", inst_id)["position"] is None  # type: ignore[index]
        assert len(mgr.list_positions("demo")) == 1
        assert mgr.list_positions("demo")[0]["channel_id"] == "heyue151"

        # 4. 选择「不跟随」 -> 仅解除归属，不平仓
        res_none = await mgr.apply_position_bindings(
            "demo",
            [{"instrument": "BTC-USDT-SWAP", "side": "long", "target_kind": "none", "target_id": None}],
        )
        assert res_none["unbound"] == 1
        assert mgr.list_positions("demo") == []
        assert demo.positions[("BTC-USDT-SWAP", "cross", "net")] == Decimal("50")

    asyncio.run(run())


def test_okx_leverage_rejection_does_not_502_or_freeze_cursor() -> None:
    """回归：OKX 返回 59108 拒绝调整杠杆时应记录告警并推进游标，不再抛出 502 卡死频道。"""
    from coinpilot_ai.server.okx_private import OkxApiError

    store, engine, demo, _live, cfg = _make_setup()
    html_pages = [
        _wrap_tg_html("heyue151", [(3300, "基线消息", _iso_now(-120), False)]),
        _wrap_tg_html(
            "heyue151",
            [
                (3300, "基线消息", _iso_now(-120), False),
                (
                    3301,
                    (
                        "【熬鹰币安实盘】\n\n"
                        "🔧 注意，大佬修改了杠杆\n"
                        "【币种】：BTCUSDT 永续 | 全仓 | 2x\n"
                        "【方向】：做多 🟩\n"
                        "【现仓位】：10 BTC\n"
                        "【开仓均价】：50000.00 USDT\n"
                        "【当前价格】：50000.00 USDT"
                    ),
                    _iso_now(-30),
                    False,
                ),
            ],
        ),
    ]
    step = {"i": 0}

    async def fake_fetch(_ch: str) -> str:
        idx = min(step["i"], len(html_pages) - 1)
        return html_pages[idx]

    async def reject_leverage(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise OkxApiError(
            "OKX 请求失败（59108）：Your account leverage is too low and has insufficient margins.",
            code="59108",
        )

    demo.set_leverage = reject_leverage

    async def run() -> None:
        mgr = SignalFollowerManager(store, engine, cfg, fetcher=fake_fetch)
        mgr.ensure_default_channels()

        res0 = await mgr.poll_channel("heyue151")
        assert res0["baseline_message_id"] == 3300

        step["i"] = 1
        res1 = await mgr.poll_channel("heyue151")
        assert res1["last_message_id"] == 3301
        results = res1["results"]
        assert isinstance(results, list) and len(results) == 1
        assert results[0]["status"] == "failed_leverage_update"
        assert "59108" in str(results[0]["reason"])

        # 再次拉取不再重复触发报错
        res2 = await mgr.poll_channel("heyue151")
        assert res2["new_messages"] == 0

    asyncio.run(run())
