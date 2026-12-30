from decimal import Decimal
import time

import pytest

from coinpilot_ai.application.service import CockpitService
from coinpilot_ai.core.config import DEFAULT_CONFIG
from coinpilot_ai.core.store import Store
from coinpilot_ai.review.journal import aggregate, summarize
from coinpilot_ai.trading.models import OrderDraft, instrument_id, number
from coinpilot_ai.trading.risk_policy import RiskPolicy
from coinpilot_ai.workbench.window import Workbench


class MemoryVault:
    def __init__(self):
        self.values = {}

    def read(self, key):
        return self.values.get(key)

    def write(self, key, value):
        self.values[key] = dict(value)

    def delete(self, key):
        self.values.pop(key, None)


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path / "workbench.sqlite3")
    yield result
    result.close()


@pytest.fixture
def service(app, tmp_path):
    config = dict(DEFAULT_CONFIG, proxy_enabled=False)
    result = CockpitService(config, tmp_path / "workbench.sqlite3", tmp_path / "icons", vault=MemoryVault(), autostart=False)
    yield result
    result.close()
    result.deleteLater()
    app.processEvents()


SPEC = {"instId": "BTC-USDT-SWAP", "state": "live", "ctType": "linear", "settleCcy": "USDT",
        "lotSz": ".01", "minSz": ".01", "tickSz": ".1", "ctVal": ".01"}


def payload(draft, positions=None, mode="net_mode", **kwargs):
    return draft.payload(SPEC, {"posMode": mode, "time": 100}, positions or [],
                         {"price": "60000", "source": "okx", "time": 100}, kwargs.get("now", 100), "cw123")


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "abc"])
def test_nonfinite_amounts_rejected(value):
    with pytest.raises(ValueError):
        number(value)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pepe", "PEPE-USDT-SWAP"),
        ("BTC", "BTC-USDT-SWAP"),
        ("1000pepe", "1000PEPE-USDT-SWAP"),
        ("ETHUSDT", "ETH-USDT-SWAP"),
        ("sol/usdt", "SOL-USDT-SWAP"),
        ("doge-usdt", "DOGE-USDT-SWAP"),
        ("ZEC-USDT-SWAP", "ZEC-USDT-SWAP"),
    ],
)
def test_instrument_id_accepts_plain_coin_names_as_usdt_swap(raw, expected):
    assert instrument_id(raw) == expected


@pytest.mark.parametrize("bad", ["", "USDT", "USDC", "USD", "12345", "BTCUSDC", "BTC-USDC-SWAP", "BTC-USD-SWAP", "ETH-BTC", "BAD-SYM!"])
def test_instrument_id_rejects_non_usdt_and_invalid_values(bad):
    with pytest.raises(ValueError):
        instrument_id(bad)


def test_order_validation_precision_freshness_and_protection():
    draft = OrderDraft("BTCUSDT", size="1.25", stop_loss="59000", take_profit="62000")
    result = payload(draft)
    assert result["side"] == "buy" and result["sz"] == "1.25"
    assert result["attachAlgoOrds"][0]["slOrdPx"] == "-1"
    with pytest.raises(ValueError, match="过期"):
        payload(draft, now=140)
    draft.size = ".015"
    with pytest.raises(ValueError, match="整数倍"):
        payload(draft)
    draft.size, draft.stop_loss = "1", "61000"
    with pytest.raises(ValueError, match="不匹配"):
        payload(draft)


def test_close_never_opens_reverse_position():
    position = {"instId": "BTC-USDT-SWAP", "mgnMode": "cross", "posSide": "net", "pos": "2", "availPos": "1"}
    draft = OrderDraft("BTC-USDT-SWAP", action="close", size="1")
    result = payload(draft, [position])
    assert result["reduceOnly"] is True and result["side"] == "sell"
    draft.size = "2"
    with pytest.raises(ValueError, match="可平"):
        payload(draft, [position])
    draft.action, draft.direction, draft.size = "open", "short", "1"
    with pytest.raises(ValueError, match="反向净仓"):
        payload(draft, [position])


def test_hedge_close_has_position_side():
    position = {"instId": "BTC-USDT-SWAP", "mgnMode": "isolated", "posSide": "short", "pos": "2"}
    result = payload(OrderDraft("BTC-USDT-SWAP", action="close", direction="short", size="1", margin="isolated"), [position], mode="long_short_mode")
    assert result["side"] == "buy" and result["posSide"] == "short"
    assert "reduceOnly" not in result


def fill(identity, size, side, pnl="0", fee="-1", pos_side="net", stamp=None, **extra):
    return dict({"billId": str(identity), "ordId": str(identity), "instId": "BTC-USDT-SWAP", "fillTime": str(stamp or identity*1000),
                 "ts": str(stamp or identity*1000), "side": side, "posSide": pos_side, "fillSz": size, "fillPx": "60000",
                 "fillPnl": pnl, "fee": fee, "feeCcy": "USDT", "mgnMode": "cross"}, **extra)


def test_journal_add_partial_close_and_reverse_fee_split():
    fills = [fill(1, "2", "buy"), fill(2, "1", "buy"), fill(3, "1", "sell", pnl="10"),
             fill(4, "3", "sell", pnl="20", fee="-3"), fill(5, "1", "buy", pnl="-5")]
    trades, unknown = aggregate(fills + [fills[0]])
    assert len(trades) == 2 and not unknown
    assert trades[0]["direction"] == "long" and trades[0]["quantity"] == 0
    assert trades[0]["realized"] == 30 and trades[0]["fees"] == -5
    assert trades[1]["direction"] == "short" and trades[1]["realized"] == -5
    assert trades[1]["fees"] == -2
    assert Decimal(summarize(trades)["known_net"]) == Decimal("18")


def test_journal_incomplete_history_and_ambiguous_funding():
    trades, _ = aggregate([fill(1, "2", "sell", pos_side="long")])
    assert trades[0]["status"] == "incomplete"
    fills = [fill(1, "2", "buy", pos_side="long"), fill(2, "2", "sell", pos_side="short")]
    bills = [{"billId": "b", "type": "8", "instId": "BTC-USDT-SWAP", "ts": "3000", "balChg": "-2", "ccy": "USDT"}]
    trades, unknown = aggregate(fills, bills)
    assert len(unknown) == 1 and all(t["funding"] == 0 for t in trades)
    bills[0]["posSide"] = "long"
    trades, unknown = aggregate(fills, bills)
    assert not unknown and trades[0]["funding"] == -2


def test_scopes_and_store_persistence(store):
    store.put("order", "1", {"value": 1}, "demo:a")
    store.put("order", "1", {"value": 2}, "live:a")
    assert store.get("order", "1", scope="demo:a")["value"] == 1
    assert store.get("order", "1", scope="live:a")["value"] == 2
    assert store.get("order", "1", scope="demo:b") is None


def test_workbench_closing_keeps_service_and_mini_compatibility(service, app):
    window = Workbench(service, lambda: None)
    window.show()
    app.processEvents()
    assert window.pages.count() == 4
    assert service.settings["watchlist"] == ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"]
    window.close()
    assert not window.isVisible() and not service.closed
    window.exiting = True
    window.show()
    assert window.close() is True
    assert service.trading_allowed()
    window.deleteLater()
    app.processEvents()


def test_real_trading_unlocked_directly_and_blocked_by_kill_switch(service):
    service.environment = "live"
    assert service.trading_allowed()
    service.set_kill_switch(True, "manual emergency stop")
    assert service.kill_switch_active
    assert not service.trading_allowed()
    service.environment = "demo"
    assert not service.trading_allowed()
    service.set_kill_switch(False)
    assert service.trading_allowed()
    service.environment = "live"
    assert service.trading_allowed()


def test_cockpit_rejects_buffered_old_quotes_without_changing_mini_feed(service):
    now = time.time()
    service.market.exchange_times["BTCUSDT"] = now - 60
    service._price("BTCUSDT", Decimal("60000"), "", "okx")
    assert "BTC-USDT-SWAP" not in service.quotes
    service.market.exchange_times["BTCUSDT"] = now
    service._price("BTCUSDT", Decimal("61000"), "", "okx")
    assert service.quotes["BTC-USDT-SWAP"]["time"] == now
    service.market.exchange_times["BTCUSDT"] = now - 1
    service._price("BTCUSDT", Decimal("60000"), "", "okx")
    assert service.quotes["BTC-USDT-SWAP"]["price"] == "61000"


def test_cloud_execution_routing_enforces_kill_switch_and_risk_policy(service, monkeypatch):
    service.save_backend(enabled=True, url="https://example.invalid", token="tok-1234567890")
    now = time.time()
    service.specs = {SPEC["instId"]: SPEC}
    service.quotes[SPEC["instId"]] = {"price": "60000", "source": "okx", "time": now}
    service.balance = {"totalEq": "10000"}
    service.account = {"posMode": "net_mode", "time": now}
    service.save_risk_policy(RiskPolicy(require_stop_loss=True).to_dict())

    calls = []

    def fake_account(env, callback):
        calls.append(("account", env))
        callback(
            {
                "account": {"posMode": "net_mode", "acctLv": "2"},
                "balance": {"totalEq": "12345"},
                "positions": [],
                "pending_orders": [],
                "algos": [],
                "time": now,
            },
            None,
        )

    def fake_submit(env, payload_data, callback):
        calls.append(("submit", env, dict(payload_data)))
        callback({"status": "filled", "order_id": "ord-1"}, None)

    monkeypatch.setattr(service.backend, "execution_account", fake_account)
    monkeypatch.setattr(service.backend, "submit_execution_order", fake_submit)

    service.refresh_account()
    assert calls[0] == ("account", "demo")
    assert service.balance["totalEq"] == "12345"

    # 缺少止损时本地风控拦截，不发往云端
    results = []
    with pytest.raises(ValueError, match="STOP_LOSS_REQUIRED"):
        service.submit_order(OrderDraft(SPEC["instId"], size="1"), source="manual", callback=lambda r, e: results.append((r, e)))
    assert len(calls) == 1 and not results

    # 带止损正常路由至云端
    service.submit_order(
        OrderDraft(SPEC["instId"], size="1", stop_loss="59000"),
        source="manual",
        callback=lambda r, e: results.append((r, e)),
    )
    assert calls[1][0] == "submit" and calls[1][1] == "demo"
    assert calls[1][2]["source"] == "manual"
    assert results[0][1] is None and results[0][0]["status"] == "filled"

    # 开启 Kill Switch 后阻断人工开仓（submit 成功后会触发一次 account 刷新）
    calls_before_kill = len(calls)
    ks_pushes = []
    risk_pushes = []
    monkeypatch.setattr(
        service.backend,
        "trigger_kill_switch",
        lambda env, active, reason, close_all, cb: (ks_pushes.append((env, active, reason, close_all)), cb({"ok": True}, None)),
    )
    monkeypatch.setattr(
        service.backend,
        "update_execution_risk",
        lambda env, pol, cb: (risk_pushes.append((env, dict(pol))), cb({"ok": True}, None)),
    )
    service.set_kill_switch(True, "测试急停")
    assert ks_pushes == [("demo", True, "测试急停", False)]
    with pytest.raises(ValueError, match="急停"):
        service.submit_order(
            OrderDraft(SPEC["instId"], size="1", stop_loss="59000"),
            source="manual",
            callback=lambda r, e: results.append((r, e)),
        )
    assert len(calls) == calls_before_kill

    # save_risk_policy 同步推送至云端，sync_risk_from_cloud 以云端为权威源拉取覆盖本地
    service.save_risk_policy({"require_stop_loss": False, "kill_switch": False})
    assert len(risk_pushes) == 1 and risk_pushes[0][0] == "demo"
    monkeypatch.setattr(
        service.backend,
        "get_execution_risk",
        lambda env, cb: cb({"env": env, "policy": {"require_stop_loss": True, "kill_switch": True, "kill_switch_reason": "云端熔断"}}, None),
    )
    service.sync_risk_from_cloud()
    assert service.kill_switch_active is True
    assert service.risk_policy().require_stop_loss is True
    assert service.risk_policy().kill_switch_reason == "云端熔断"


def test_review_only_sends_unassigned_costs_relevant_to_selected_trades(service):
    row = fill(1, "1", "buy", fee="-.01", feeCcy="BTC")
    service.store.put("fills", "1", row, service.scope)
    service.store.put("fills", "2", fill(2, "1", "sell"), service.scope)
    other = dict(fill(3, "1", "buy", fee="-.02", feeCcy="BTC"), instId="ETH-USDT-SWAP")
    service.store.put("fills", "3", other, service.scope)
    trades, _ = service.journal()
    selected = next(t["id"] for t in trades if t["instrument"] == "BTC-USDT-SWAP")
    context = service.review_context([selected], 0, time.time())
    assert len(context["unassigned_costs"]) == 1
    assert context["unassigned_costs"][0]["trade"] == selected
