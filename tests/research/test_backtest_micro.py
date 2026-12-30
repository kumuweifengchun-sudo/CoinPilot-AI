"""回测成交时序与指标增量一致性校验。"""
from decimal import Decimal

import pytest

from coinpilot_ai.research.backtest import run_backtest


def test_backtest_enters_next_open_and_uses_stop_on_ambiguous_bar():
    closes = [1, 1, 1, 3, 4]
    rows = []
    for i, close in enumerate(closes):
        high, low = (5, 2) if i == 4 else (close, close)
        rows.append([str((i+1)*900000), str(close), str(high), str(low), str(close), "10", "0", "0", "1"])
    strategy = {"bar": "15m", "direction": "long", "stop_percent": "1", "target_percent": "1",
                "risk_percent": "1", "conditions": [{"metric": "indicator", "indicator": {"kind": "MA", "params": {"period": 2}},
                                                    "op": "cross_above", "threshold": "1.5"}]}
    spec = {"ctType": "linear", "settleCcy": "USDT", "ctVal": "1", "lotSz": "1", "minSz": "1"}
    result = run_backtest(rows, strategy, spec, fee_rate="0", slippage_bps="0")
    assert len(result["trades"]) == 1
    trade = result["trades"][0]
    assert trade["entry_time"] == int(rows[4][0])
    assert trade["entry"] == Decimal("4")
    assert trade["cause"] == "stop" and trade["ambiguous"]
    assert trade["net"] < 0


@pytest.mark.parametrize("kind", ["MA", "EMA", "BOLL", "DONCHIAN", "MACD", "RSI", "ATR", "STOCHASTIC", "VWAP", "SUPERTREND", "VOLUME_MA"])
def test_streaming_backtest_matches_batch_indicator_oracle(kind, monkeypatch):
    import math
    from types import SimpleNamespace
    from coinpilot_ai.research import backtest
    from coinpilot_ai.market.indicators import calculate
    rows = [(900000*(i+1), 100+math.sin(i/8), 104., 96., 100+math.sin(i/8), 10., 0., 0., 1) for i in range(160)]
    strategy = {"bar": "15m", "direction": "long", "stop_percent": "1", "target_percent": "1",
                "risk_percent": "1", "conditions": [{"metric": "indicator", "indicator": {"kind": kind},
                                                       "op": "above", "threshold": "50"}]}
    spec = {"ctType": "linear", "settleCcy": "USDT", "ctVal": "1", "lotSz": "1", "minSz": "1"}
    actual = run_backtest(rows, strategy, spec)
    class BatchOracle:
        def __init__(self, spec, bar, *, catalog):
            self.spec, self.bar, self.rows = spec, bar, []
            self.catalog = catalog
            self.state = SimpleNamespace(result=None)
        def push(self, row):
            self.rows.append(row)
            self.state.result = calculate(self.rows, self.spec, bar=self.bar, catalog=self.catalog)
    monkeypatch.setattr(backtest, "IndicatorStream", BatchOracle)
    assert actual == run_backtest(rows, strategy, spec)


def test_backtest_pages_history_and_limits_curve(tmp_path):
    from coinpilot_ai.market.history import HistoryData
    rows = HistoryData.create(((60000*(i+1), 100., 101., 99., 100., 10., 0., 0., 1) for i in range(12000)), 60000)
    strategy = {"bar": "1m", "direction": "long", "stop_percent": "1", "target_percent": "1",
                "risk_percent": "1", "conditions": [{"metric": "indicator", "indicator": {"kind": "MA"},
                                                       "op": "above", "threshold": "1000"}]}
    spec = {"ctType": "linear", "settleCcy": "USDT", "ctVal": "1", "lotSz": "1", "minSz": "1"}
    try:
        result = run_backtest(rows, strategy, spec)
        assert result["coverage"]["bars"] == 12000
        assert len(result["equity_curve"]) <= 4096
        assert result["equity_curve"][-1]["time"] == rows[-1][0]
        assert len(rows.pages) <= 2
        with pytest.raises(ValueError, match="取消"):
            run_backtest(rows, strategy, spec, cancelled=lambda: True)
    finally:
        rows.close()
