"""验证量化总控台、标题栏急停联动、AI 三档权限切换、Co-pilot 审批卡片与一键部署云端策略。"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
import time

from PyQt6.QtWidgets import QApplication, QDialog
import pytest

from coinpilot_ai.ai.models import JsonValue
from coinpilot_ai.application.service import CockpitService
from coinpilot_ai.core.config import DEFAULT_CONFIG
from coinpilot_ai.research.strategy_panel import StrategyPage
from coinpilot_ai.workbench.ai_cells import AiActionProposalCard
from coinpilot_ai.workbench.signal_dialog import SignalChannelDialog
from coinpilot_ai.workbench.window import Workbench


class EmptyVault:
    def read(self, key: str) -> dict[str, str] | None:
        return None


@pytest.fixture
def console(tmp_path: Path, app: QApplication) -> Iterator[tuple[Workbench, CockpitService]]:
    service = CockpitService(
        dict(DEFAULT_CONFIG, proxy_enabled=False),
        tmp_path / "console.sqlite3",
        tmp_path / "icons",
        vault=EmptyVault(),
        autostart=False,
    )
    service.refresh_market = lambda: None
    service.refresh_account = lambda: None
    service.fetch_candles = lambda inst, bar: None
    window = Workbench(service)
    window.resize(1440, 900)
    window.show()
    app.processEvents()
    try:
        yield window, service
    finally:
        window.exiting = True
        window.close()
        service.close()
        window.deleteLater()
        service.deleteLater()
        app.processEvents()


def test_quant_console_navigation_kill_switch_and_risk_persistence(
    console: tuple[Workbench, CockpitService],
    app: QApplication,
) -> None:
    window, service = console
    assert window.pages.count() == 4
    assert [btn.text() for btn in window.title_bar.navigation] == ["工作台", "量化", "复盘", "设置"]

    # 标题栏急停按钮与量化总控台双向联动
    window.title_bar.kill_switch_button.click()
    app.processEvents()
    assert service.kill_switch_active
    assert window.quant_console.kill_button.isChecked()

    window.quant_console.kill_button.click()
    app.processEvents()
    assert not service.kill_switch_active
    assert not window.title_bar.kill_switch_button.isChecked()

    # 标题栏与量化总控台同步展示交易账户总余额（含单币种 details 回退）
    service.balance = {
        "totalEq": "12345.678",
        "availEq": "",
        "details": [{"ccy": "USDT", "eq": "12345.678", "availBal": "9800.5", "upl": "125.4"}],
    }
    service.updated.emit("account")
    assert window.title_bar.balance_badge.text() == "总余额 12,345.68 U"
    assert "可用余额：9,800.50 U" in window.title_bar.balance_badge.toolTip()
    assert "未实现盈亏：+125.40 U" in window.title_bar.balance_badge.toolTip()
    assert window.quant_console.account_balance_badge.text() == "总余额 12,345.68 U"
    assert "账户总余额 12,345.68 U" in window.account_summary.text()
    assert "可用余额 9,800.50 U" in window.account_summary.text()
    assert not window.title_bar.is_drag_region(
        window.title_bar.balance_badge.mapTo(window.title_bar, window.title_bar.balance_badge.rect().center())
    )

    # 验证资金历史弹窗（含后端数据加载与本地回退）
    from coinpilot_ai.workbench.balance_history_dialog import BalanceHistoryDialog

    now_ms = int(time.time() * 1000)
    dlg_bal = BalanceHistoryDialog(service, env="demo", parent=window)
    dlg_bal.populate(
        {
            "env": "demo",
            "days": 30,
            "curve": [
                {"time": now_ms - 86400_000, "equity": "10000", "source": "bill"},
                {"time": now_ms, "equity": "12345.68", "source": "live"},
            ],
            "bills": [
                {
                    "bill_id": "b_1",
                    "ts": now_ms - 3600_000,
                    "type": "2",
                    "type_label": "交易",
                    "inst_id": "BTC-USDT-SWAP",
                    "bal_chg": "2345.68",
                    "pnl": "2360.00",
                    "fee": "-14.32",
                    "bal": "12345.68",
                }
            ],
            "summary": {
                "current_equity": "12345.68",
                "avail_equity": "9800.50",
                "upl": "125.40",
                "start_equity": "10000",
                "change_usdt": "2345.68",
                "change_pct": "23.4568",
                "high_equity": "12345.68",
                "low_equity": "10000",
                "max_drawdown_pct": "0",
                "net_transfer": "0",
                "total_fee": "-14.32",
                "total_funding": "0",
            },
            "warnings": [],
        },
        None,
    )
    assert dlg_bal.kpi_values["current"].text() == "12,345.68 U"
    assert "+2,345.68 U (+23.46%)" == dlg_bal.kpi_values["change"].text()
    assert dlg_bal.bills_table.rowCount() == 1
    assert dlg_bal.bills_table.item(0, 2).text() == "BTC"  # type: ignore[union-attr]
    assert dlg_bal.bills_table.item(0, 3).text() == "+2,345.68 U"  # type: ignore[union-attr]
    dlg_bal.deleteLater()

    # 风控表单保存并持久化
    qc = window.quant_console
    assert [qc.main_tabs.tabText(i) for i in range(qc.main_tabs.count())] == [
        "策略实例",
        "TG 信号跟单",
        "可配置风控策略",
        "执行与 AI 审计日志",
    ]
    qc.daily_enabled.setChecked(True)
    qc.daily_usdt.setText("250")
    qc.ai_budget.setText("400")
    qc.max_leverage.setText("5")
    qc.allowed_instruments.setText("BTCUSDT, ETH-USDT-SWAP")
    qc.save_risk_policy()
    saved = service.risk_policy(qc.current_env())
    assert saved.daily_loss_limit_enabled is True
    assert str(saved.daily_loss_limit_usdt) == "250"
    assert str(saved.ai_autonomous_max_order_usdt) == "400"
    assert saved.allowed_instruments == ("BTC-USDT-SWAP", "ETH-USDT-SWAP")
    assert qc.audit_table.rowCount() >= 1


def test_ai_chat_permission_selector_and_copilot_proposal_card(
    console: tuple[Workbench, CockpitService],
) -> None:
    window, service = console
    panel = window.ai_chat
    assert service.ai_permission_mode == "plan"

    idx = panel.permission_mode.findData("autonomous")
    panel.permission_mode.setCurrentIndex(idx)
    assert service.ai_permission_mode == "autonomous"

    idx_copilot = panel.permission_mode.findData("copilot")
    panel.permission_mode.setCurrentIndex(idx_copilot)
    assert service.ai_permission_mode == "copilot"

    # 测试 Co-pilot 提案卡片批准执行与防重复点击
    calls: list[dict[str, JsonValue]] = []

    def approve(prop: dict[str, JsonValue]) -> dict[str, object]:
        calls.append(prop)
        return {"status": "submitted", "client_id": "cp_test_1"}

    proposal: dict[str, JsonValue] = {
        "proposal": True,
        "proposal_id": "prop_1",
        "proposal_kind": "order",
        "draft": {
            "instrument": "BTC-USDT-SWAP",
            "action": "open",
            "direction": "long",
            "order_type": "market",
            "size": "1",
            "margin": "cross",
            "stop_loss": "48000",
            "reason": "趋势突破",
        },
    }
    card = AiActionProposalCard(proposal, approve)
    card.approve_button.click()
    card.approve_button.click()
    assert len(calls) == 1
    assert not card.approve_button.isEnabled()
    assert "cp_test_1" in card.result_label.text()
    card.deleteLater()


def test_strategy_page_deploy_to_cloud_creates_execution_instance(
    console: tuple[Workbench, CockpitService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window, service = console
    created: list[tuple[str, dict[str, object]]] = []

    service.backend.configure(enabled=True, base_url="https://example.invalid", token="tok_" + "x" * 20)

    def fake_create(
        env: str,
        body: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, object | None], None],
    ) -> str:
        created.append((env, dict(body)))
        callback({"item": {"instance_id": "inst_1"}}, None)
        return "req_1"

    def fake_noop(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(service.backend, "create_execution_instance", fake_create)
    monkeypatch.setattr(service.backend, "execution_status", fake_noop)
    monkeypatch.setattr(service.backend, "list_execution_instances", fake_noop)
    monkeypatch.setattr(service.backend, "list_execution_audit", fake_noop)
    monkeypatch.setattr(QDialog, "exec", lambda self: QDialog.DialogCode.Accepted)

    page = window.strategy_page
    assert isinstance(page, StrategyPage)
    page.presets.setCurrentIndex(1)
    page.name.setText("云端部署测试")
    page.deploy_to_cloud()

    assert len(created) == 1
    env, body = created[0]
    assert env in ("demo", "live")
    assert body["name"] == "云端部署测试"
    assert isinstance(body["strategy"], dict)
    assert window.pages.currentWidget() is window.quant_console


def test_quant_console_tg_signals_tab_dialog_and_close_position(
    console: tuple[Workbench, CockpitService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window, service = console
    qc = window.quant_console
    service.backend.configure(enabled=True, base_url="https://example.invalid", token="tok_" + "x" * 20)

    closed_calls: list[tuple[str, str, str, str]] = []

    def fake_channels(cb: Callable[[dict[str, object] | None, object | None], None]) -> str:
        cb({
            "status": {"enabled": True, "running": True, "channels_enabled": 1, "channels_total": 1},
            "items": [{
                "channel_id": "heyue151",
                "channel": "heyue151",
                "name": "熬鹰币安实盘 (heyue151)",
                "env": "demo",
                "enabled": True,
                "allowed_symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
                "initial_margin_pct": "50",
                "max_margin_pct": "90",
                "follow_leverage": True,
                "max_leverage_cap": None,
                "skip_leverage_above": "20",
                "snapshot_close_fallback": True,
                "state": {"last_message_id": 3290, "last_signal_summary": "基线就绪"},
            }],
        }, None)
        return "r1"

    def fake_positions(env: str, cb: Callable[[dict[str, object] | None, object | None], None]) -> str:
        cb({
            "env": env,
            "items": [{
                "key": "heyue151:BTC-USDT-SWAP:short",
                "channel_id": "heyue151",
                "instrument": "BTC-USDT-SWAP",
                "side": "short",
                "leverage": "10",
                "local_size": "100",
                "local_avg_px": "50000",
                "protection_algo_id": "algo_1234567890",
                "updated_at": time.time(),
            }],
        }, None)
        return "r2"

    def fake_events(cb: Callable[[dict[str, object] | None, object | None], None], *, channel_id: str | None = None, limit: int = 50) -> str:
        cb({
            "items": [{
                "id": "ev1",
                "time": time.time(),
                "channel_id": "heyue151",
                "env": "demo",
                "instrument": "BTC-USDT-SWAP",
                "status": "baseline_initialized",
                "reason": "基线 #3290",
            }],
        }, None)
        return "r3"

    def fake_close(
        env: str,
        channel_id: str,
        instrument: str,
        side: str,
        cb: Callable[[dict[str, object] | None, object | None], None],
        *,
        reason: str = "",
    ) -> str:
        closed_calls.append((env, channel_id, instrument, side))
        cb({"result": {"status": "filled"}}, None)
        return "r4"

    monkeypatch.setattr(service.backend, "list_signal_channels", fake_channels)
    monkeypatch.setattr(service.backend, "list_signal_positions", fake_positions)
    monkeypatch.setattr(service.backend, "list_signal_events", fake_events)
    monkeypatch.setattr(service.backend, "close_signal_position", fake_close)
    monkeypatch.setattr("PyQt6.QtWidgets.QMessageBox.warning", lambda *a, **k: QMessageBox.StandardButton.Yes)

    from PyQt6.QtWidgets import QMessageBox
    service.specs["BTC-USDT-SWAP"] = {"ctVal": "0.01", "ctMult": "1", "lotSz": "1", "minSz": "1", "tickSz": "0.1"}
    service.quotes["BTC-USDT-SWAP"] = {"price": "49000", "time": time.time(), "source": "cloud"}
    qc.refresh_signals("demo")
    assert qc.signal_channels_table.rowCount() == 1
    assert ">20x跳过" in qc.signal_channels_table.item(0, 6).text()  # type: ignore[union-attr]
    assert qc.signal_positions_table.rowCount() == 1
    # 100 张 * 0.01 BTC = 1 BTC；空单均价 50000，当前价 49000 -> 仓位 49,000.00 U，浮盈 +1,000.00 U (+20.0%)
    assert qc.signal_positions_table.item(0, 2).text() == "做空"  # type: ignore[union-attr]
    assert qc.signal_positions_table.item(0, 4).text() == "49,000.00 U"  # type: ignore[union-attr]
    assert qc.signal_positions_table.item(0, 6).text() == "49000"  # type: ignore[union-attr]
    assert "+1,000.00 U (+20.0%)" == qc.signal_positions_table.item(0, 7).text()  # type: ignore[union-attr]

    # 行情价变动后无需重新拉后端，表格实时刷新当前价与浮亏
    service.quotes["BTC-USDT-SWAP"] = {"price": "51000", "time": time.time(), "source": "cloud"}
    service.updated.emit("price")
    assert qc.signal_positions_table.item(0, 4).text() == "51,000.00 U"  # type: ignore[union-attr]
    assert qc.signal_positions_table.item(0, 6).text() == "51000"  # type: ignore[union-attr]
    assert "-1,000.00 U (-20.0%)" == qc.signal_positions_table.item(0, 7).text()  # type: ignore[union-attr]
    assert qc.signal_events_table.rowCount() == 1

    # 测试「最近消息」弹窗展示原始 TG 消息
    from coinpilot_ai.integrations.transport import ApiError
    from coinpilot_ai.workbench.quant_panel import _RecentMessagesDialog

    def fake_poll_recent(
        cid: str,
        cb: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        dry_run: bool = False,
    ) -> None:
        assert dry_run is True
        cb({
            "channel_id": cid,
            "messages_count": 2,
            "recent_messages": [
                {"message_id": 3302, "sent_at": time.time(), "text": "BTC 做多 10x 进场 95000", "edited": False, "forwarded": False},
                {"message_id": 3301, "sent_at": time.time() - 60, "text": "ETH 止损移至保本", "edited": True, "forwarded": False},
            ],
        }, None)

    msg_dlg = _RecentMessagesDialog("熬鹰币安实盘", "heyue151", lambda cb: fake_poll_recent("heyue151", cb, dry_run=True))
    msg_dlg.reload()
    assert "展示 2 条" in msg_dlg.count_badge.text()
    msg_dlg.deleteLater()

    qc.signal_positions_table.selectRow(0)
    qc.close_selected_signal_position()
    assert closed_calls == [("demo", "heyue151", "BTC-USDT-SWAP", "short")]

    from coinpilot_ai.workbench.position_sync_dialog import PositionBindingDialog

    dlg_bind = PositionBindingDialog(
        env="demo",
        positions=[{
            "instrument": "BTC-USDT-SWAP",
            "side": "long",
            "leverage": "10",
            "size": "50",
            "avg_px": "60000",
            "binding_kind": "none",
            "binding_id": "",
            "binding_label": "未跟随（手动）",
        }],
        channels=[{"channel_id": "heyue151", "name": "熬鹰币安实盘", "enabled": True}],
        strategies=[
            {"instance_id": "inst_btc", "name": "BTC 4H趋势", "instrument": "BTC-USDT-SWAP", "bar": "4H"},
            {"instance_id": "inst_eth", "name": "ETH 4H趋势", "instrument": "ETH-USDT-SWAP", "bar": "4H"},
        ],
    )
    combo = dlg_bind.table.cellWidget(0, 6)
    from PyQt6.QtWidgets import QComboBox
    assert isinstance(combo, QComboBox)
    # 仅应包含：不跟随 + heyue151 + 同合约 inst_btc（不包含 ETH 策略）
    assert combo.count() == 3
    combo.setCurrentIndex(2)
    assert dlg_bind.bindings() == [{
        "instrument": "BTC-USDT-SWAP",
        "side": "long",
        "target_kind": "strategy",
        "target_id": "inst_btc",
    }]
    dlg_bind.deleteLater()

    applied_calls: list[tuple[str, list[dict[str, object]]]] = []

    def fake_live_positions(
        env: str,
        cb: Callable[[dict[str, object] | None, object | None], None],
    ) -> str:
        cb({
            "env": env,
            "items": [{
                "instrument": "BTC-USDT-SWAP",
                "side": "long",
                "leverage": "10",
                "size": "50",
                "avg_px": "60000",
                "binding_kind": "signal",
                "binding_id": "heyue151",
                "binding_label": "TG跟单 · 熬鹰币安实盘",
            }],
            "channels": [{"channel_id": "heyue151", "name": "熬鹰币安实盘", "enabled": True}],
            "strategies": [],
        }, None)
        return "r5"

    def fake_apply_bindings(
        env: str,
        bindings: list[dict[str, object]],
        cb: Callable[[dict[str, object] | None, object | None], None],
    ) -> str:
        applied_calls.append((env, bindings))
        cb({"env": env, "bound_signal": 1, "bound_strategy": 0, "unbound": 0, "items": []}, None)
        return "r6"

    monkeypatch.setattr(service.backend, "list_live_positions_for_binding", fake_live_positions)
    monkeypatch.setattr(service.backend, "apply_position_bindings", fake_apply_bindings)
    monkeypatch.setattr(service.backend, "execution_status", lambda *a, **k: None)
    monkeypatch.setattr(service.backend, "list_execution_instances", lambda *a, **k: None)
    monkeypatch.setattr(service.backend, "list_execution_audit", lambda *a, **k: None)
    monkeypatch.setattr(QDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    qc.sync_signal_positions()
    assert applied_calls == [("demo", [{
        "instrument": "BTC-USDT-SWAP",
        "side": "long",
        "target_kind": "signal",
        "target_id": "heyue151",
    }])]
    assert "绑定跟单 1 个" in qc.feedback.text()

    dlg = SignalChannelDialog(qc, default_env="demo")
    dlg.channel_edit.setText("https://t.me/test_chan")
    dlg.skip_leverage_edit.setText("25")
    dlg.snapshot_fallback_check.setChecked(True)
    fm_idx = dlg.sizing_mode_combo.findData("fixed_budget")
    dlg.sizing_mode_combo.setCurrentIndex(fm_idx)
    with pytest.raises(ValueError, match="本金预算"):
        dlg.payload()
    dlg.budget_usdt_edit.setText("200")
    payload = dlg.payload()
    assert payload["skip_leverage_above"] == "25"
    assert payload["snapshot_close_fallback"] is True
    assert payload["sizing_mode"] == "fixed_budget"
    assert payload["budget_usdt"] == "200"
    dlg.deleteLater()
