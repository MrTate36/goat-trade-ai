"""Indicators, strategies, backtester and risk engine."""
import ast
import pathlib
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from app import indicators as ind
from app.backtest.engine import CostModel, run_backtest
from app.backtest.walkforward import walk_forward
from app.marketdata.base import CATALOG
from app.marketdata.simulated import SimulatedProvider
from app.risk.engine import (AccountSnapshot, OpenPos, RiskConfig, TradeTerms, account_gates, evaluate, size_position,
                             validate_config_change)
from app.strategies.library import STRATEGIES


@pytest.fixture(scope="module")
def df():
    return SimulatedProvider(seed=3).get_bars("SPY", "1h", 900)


def test_rsi_bounds(df):
    r = ind.rsi(df["close"]).dropna()
    assert ((r >= 0) & (r <= 100)).all()


@pytest.mark.parametrize("name", list(STRATEGIES))
def test_no_lookahead(df, name):
    """A signal at bar k must be identical whether or not future bars exist."""
    strat = STRATEGIES[name]
    full = strat.compute(df)
    for k in (450, 600, 750, 899):
        part = strat.compute(df.iloc[:k])
        assert part["signal"].iloc[-1] == full["signal"].iloc[k - 1], f"{name} changed signal at bar {k}"
        if part["signal"].iloc[-1] != 0:
            assert part["stop"].iloc[-1] == pytest.approx(full["stop"].iloc[k - 1])


def test_stops_on_correct_side(df):
    for s in STRATEGIES.values():
        out = s.compute(df)
        longs, shorts = out[out.signal > 0], out[out.signal < 0]
        assert (longs["stop"] < df.loc[longs.index, "close"]).all()
        assert (shorts["stop"] > df.loc[shorts.index, "close"]).all()


def test_costs_reduce_pnl(df):
    s = STRATEGIES["ma_crossover"]
    free = run_backtest(df, s, costs=CostModel(0, 0, 0), start=200)
    costly = run_backtest(df, s, costs=CostModel(10, 10, 10), start=200)
    assert free.metrics["trades"] == costly.metrics["trades"] > 0
    assert costly.metrics["net_pnl"] < free.metrics["net_pnl"]
    assert costly.metrics["total_fees"] > 0


def test_stop_assumed_first_when_both_hit():
    idx = pd.date_range("2025-01-01", periods=300, freq="h", tz="UTC")
    close = np.linspace(100, 101, 300)
    d = pd.DataFrame({"open": close, "high": close + 0.1, "low": close - 0.1, "close": close, "volume": 1.0}, index=idx)
    sig = pd.DataFrame({"signal": 0, "stop": np.nan}, index=idx)
    sig.iloc[250, 0], sig.iloc[250, 1] = 1, close[250] - 1
    d.iloc[252, d.columns.get_loc("high")] = 200  # target hit...
    d.iloc[252, d.columns.get_loc("low")] = 50    # ...and stop hit in the same bar
    r = run_backtest(d, STRATEGIES["ma_crossover"], signals=sig, costs=CostModel(0, 0, 0), start=200)
    assert r.trades[0].exit_reason == "stop"


def test_walk_forward_reports_oos(df):
    wf = walk_forward(df, STRATEGIES["macd"], costs=CostModel(), timeframe="1h")
    assert {"trades", "profit_factor", "sharpe", "max_drawdown_pct", "by_regime"} <= set(wf.oos)
    assert len(wf.chosen_params) == 4


# ------------------------------------------------------------------ risk

def acct(**kw):
    base = dict(mode="paper", equity=100_000, cash=100_000, buying_power=100_000, start_of_day_equity=100_000,
                start_of_week_equity=100_000, realized_today=0, realized_week=0)
    base.update(kw)
    return AccountSnapshot(**base)


INST = CATALOG["AAPL"]


def test_default_config_is_conservative():
    c = RiskConfig()
    assert c.max_risk_per_trade_pct == 0.5 and c.min_risk_reward == 2.0
    assert not (c.allow_leverage or c.allow_margin or c.allow_short or c.allow_options or c.allow_futures)


def test_sizing_risks_half_percent():
    qty, info = size_position(100.0, 95.0, acct(), RiskConfig(), INST)
    assert qty * 5.0 == pytest.approx(500, rel=1e-3) and info["binding_constraint"] == "risk"
    qty, info = size_position(100.0, 98.0, acct(), RiskConfig(), INST)  # 20% notional cap binds first
    assert qty == pytest.approx(200) and info["binding_constraint"] == "position_size"


def test_sizing_ignores_loss_streak():
    """No martingale: a losing streak never increases size."""
    q1, _ = size_position(100, 98, acct(), RiskConfig(), INST)
    q2, _ = size_position(100, 98, acct(consecutive_losses=2), RiskConfig(), INST)
    assert q2 <= q1


def _terms(**kw):
    t = dict(symbol="AAPL", asset_class="stock", side="buy", quantity=200, entry=100, stop=98, take_profits=[104, 106, 108])
    t.update(kw)
    return TradeTerms(**t)


def _quote(px=100.0):
    from app.marketdata.base import Quote
    import time
    return Quote("AAPL", px - 0.01, px + 0.01, px, time.time(), "TEST", True)


MK = ["stock", "etf", "crypto", "forex", "commodity"]


def test_valid_trade_allowed():
    d = evaluate(_terms(), acct(), RiskConfig(), INST, _quote(), approved_markets=MK, reference_price=100.01)
    assert d.allowed, d.violations


@pytest.mark.parametrize("terms,code", [
    (dict(take_profits=[103, 106, 108]), "MIN_RR"),
    (dict(quantity=1000), "MAX_RISK"),
    (dict(side="sell", stop=102, take_profits=[96, 94, 92]), "SHORT_DISABLED"),
    (dict(stop=101), "BAD_STOP"),
])
def test_rule_violations(terms, code):
    d = evaluate(_terms(**terms), acct(), RiskConfig(), INST, _quote(), approved_markets=MK)
    assert not d.allowed and code in {v.code for v in d.violations}


def test_gates():
    cfg = RiskConfig()
    assert "DAILY_LOSS_LIMIT" in {v.code for v in account_gates(acct(equity=97_900), cfg)}
    assert "DAILY_PROFIT_TARGET" in {v.code for v in account_gates(acct(equity=103_100), cfg)}
    assert "KILL_SWITCH" in {v.code for v in account_gates(acct(kill_switch=True), cfg)}
    now = datetime.now(timezone.utc)
    assert "CONSECUTIVE_LOSSES" in {v.code for v in account_gates(acct(consecutive_losses=3, last_loss_at=now), cfg)}
    assert not account_gates(acct(consecutive_losses=3, last_loss_at=now - timedelta(hours=25)), cfg)
    pos = [OpenPos("X", "long", 1, 1, 1, 0.9)] * 3
    assert "MAX_OPEN_POSITIONS" in {v.code for v in account_gates(acct(positions=pos), cfg)}


def test_spread_slippage_and_blackout():
    d = evaluate(_terms(), acct(), RiskConfig(), INST, _quote(100.5), approved_markets=MK, reference_price=100.0,
                 blackout=["FOMC"])
    codes = {v.code for v in d.violations}
    assert {"SLIPPAGE", "NEWS_BLACKOUT"} <= codes


def test_derivatives_and_unapproved_markets_blocked():
    d = evaluate(_terms(asset_class="futures"), acct(), RiskConfig(), INST, _quote(), approved_markets=MK + ["futures"])
    assert "DERIVATIVES_DISABLED" in {v.code for v in d.violations}
    d = evaluate(_terms(), acct(), RiskConfig(), INST, _quote(), approved_markets=["crypto"])
    assert "MARKET_NOT_APPROVED" in {v.code for v in d.violations}


def test_cannot_loosen_risk_during_lockout_and_hard_limits():
    old = RiskConfig()
    probs = validate_config_change(old, RiskConfig(max_risk_per_trade_pct=1.0), acct(equity=97_000))
    assert probs and "Cannot loosen" in probs[0]
    assert RiskConfig(max_risk_per_trade_pct=50).clamped().max_risk_per_trade_pct == 2.0


def test_execution_never_imports_ai():
    root = pathlib.Path(__file__).parents[1] / "app"
    for f in list((root / "execution").glob("*.py")) + list((root / "risk").glob("*.py")) + list((root / "approvals").glob("*.py")):
        tree = ast.parse(f.read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mod = getattr(node, "module", "") or ""
                names = [a.name for a in node.names]
                assert "ai" not in mod.split(".") and not any(n.startswith("app.ai") for n in names), f"{f} imports AI"


def test_metrics_are_json_serialisable(df):
    import json
    from app.backtest.engine import json_safe
    wf = walk_forward(df, STRATEGIES["bollinger"], costs=CostModel(), timeframe="1h")
    json.dumps(wf.default_oos)  # stored inside proposals -> must be plain JSON
    json.dumps(json_safe(wf.to_dict()))
