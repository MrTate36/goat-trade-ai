"""Event-driven single-position backtester with realistic frictions.

Conventions (chosen to avoid look-ahead and to err on the pessimistic side):
* A signal is evaluated on bar *i* close; the order fills at bar *i+1* open.
* Entries pay half the spread + slippage; stop exits pay half spread + slippage
  and fill at the worse of the stop or the gap-open price.
* If stop and target are both touched inside one bar, the stop is assumed first.
* Commission is charged on notional for both legs.
* Fixed-fractional sizing, notional capped at equity (no leverage).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

from .. import indicators as ind
from ..marketdata.base import TIMEFRAMES
from ..strategies.library import Strategy


@dataclass
class CostModel:
    fee_bps: float = 1.0
    spread_bps: float = 2.0
    slippage_bps: float = 2.0


@dataclass
class Trade:
    direction: int
    signal_time: str
    entry_time: str
    exit_time: str
    entry: float
    exit: float
    stop: float
    target: float
    qty: float
    pnl: float
    r_multiple: float
    fees: float
    exit_reason: str
    regime: str
    bars_held: int


@dataclass
class BacktestResult:
    trades: list[Trade]
    equity: list[float]
    metrics: dict = field(default_factory=dict)

    def to_dict(self, include_trades: bool = False) -> dict:
        d = {"metrics": self.metrics}
        if include_trades:
            d["trades"] = [asdict(t) for t in self.trades]
            step = max(1, len(self.equity) // 300)
            d["equity"] = self.equity[::step]
        return d


def run_backtest(df: pd.DataFrame, strategy: Strategy, params: dict | None = None, *,
                 costs: CostModel | None = None, rr: float = 2.0, max_bars: int = 60,
                 risk_per_trade: float = 0.005, start_equity: float = 100_000.0,
                 start: int = 0, end: int | None = None, timeframe: str = "1h",
                 allow_short: bool = True, signals: pd.DataFrame | None = None,
                 regimes: pd.Series | None = None) -> BacktestResult:
    costs = costs or CostModel()
    end = len(df) if end is None else end
    sig = signals if signals is not None else strategy.compute(df, params)
    reg = regimes if regimes is not None else ind.market_regime(df)
    o, h, l, c = (df[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    s_arr, stop_arr = sig["signal"].to_numpy(), sig["stop"].to_numpy(float)
    reg_arr = reg.to_numpy()
    idx = df.index
    entry_cost = (costs.spread_bps / 2 + costs.slippage_bps) / 10_000
    fee = costs.fee_bps / 10_000

    equity = start_equity
    curve: list[float] = []
    trades: list[Trade] = []
    pos = None  # dict
    i = max(start, 1)
    curve.extend([equity] * (i - start))
    while i < end:
        if pos is None:
            j = i - 1  # signal bar
            d = int(s_arr[j])
            if d != 0 and (allow_short or d > 0) and not math.isnan(stop_arr[j]) and j >= start:
                px = o[i] * (1 + d * entry_cost)
                stop = stop_arr[j]
                risk_unit = (px - stop) * d
                if risk_unit > 0:
                    qty = min(equity * risk_per_trade / risk_unit, equity / px)
                    pos = {"d": d, "entry": px, "stop": stop, "target": px + d * rr * risk_unit,
                           "qty": qty, "i0": i, "sig_i": j, "fees": qty * px * fee}
                    equity -= pos["fees"]
        if pos is not None:
            d, stop, tgt = pos["d"], pos["stop"], pos["target"]
            exit_px = reason = None
            hit_stop = (l[i] <= stop) if d > 0 else (h[i] >= stop)
            hit_tgt = (h[i] >= tgt) if d > 0 else (l[i] <= tgt)
            if hit_stop:
                gap = o[i] if ((d > 0 and o[i] < stop) or (d < 0 and o[i] > stop)) and i > pos["i0"] else stop
                exit_px, reason = gap * (1 - d * entry_cost), "stop"
            elif hit_tgt:
                exit_px, reason = tgt * (1 - d * costs.spread_bps / 20_000), "target"
            elif i - pos["i0"] >= max_bars or i == end - 1:
                exit_px, reason = c[i] * (1 - d * entry_cost), "time" if i < end - 1 else "end"
            if exit_px is not None:
                gross = (exit_px - pos["entry"]) * d * pos["qty"]
                xfee = pos["qty"] * exit_px * fee
                equity += gross - xfee
                total_fees = pos["fees"] + xfee
                risk_cash = (pos["entry"] - pos["stop"]) * d * pos["qty"]
                pnl = gross - total_fees
                trades.append(Trade(d, str(idx[pos["sig_i"]]), str(idx[pos["i0"]]), str(idx[i]), pos["entry"], exit_px,
                                    pos["stop"], pos["target"], pos["qty"], pnl, pnl / risk_cash if risk_cash else 0.0,
                                    total_fees, reason, str(reg_arr[pos["sig_i"]]), i - pos["i0"] + 1))
                pos = None
                curve.append(equity)
            else:
                curve.append(equity + (c[i] - pos["entry"]) * d * pos["qty"])
        else:
            curve.append(equity)
        i += 1
    res = BacktestResult(trades, curve)
    res.metrics = compute_metrics(trades, curve, start_equity, timeframe)
    return res


def compute_metrics(trades: list[Trade], curve: list[float], start_equity: float, timeframe: str) -> dict:
    n = len(trades)
    pnls = np.array([t.pnl for t in trades]) if n else np.array([])
    rs = np.array([t.r_multiple for t in trades]) if n else np.array([])
    wins, losses = pnls[pnls > 0], pnls[pnls <= 0]
    eq = np.array(curve) if curve else np.array([start_equity])
    peak = np.maximum.accumulate(eq)
    dd = ((eq - peak) / peak).min() if len(eq) else 0.0
    rets = np.diff(eq) / eq[:-1] if len(eq) > 1 else np.array([])
    bars_per_year = 365 * 86400 / TIMEFRAMES.get(timeframe, 3600)
    sharpe = float(rets.mean() / rets.std() * math.sqrt(bars_per_year)) if len(rets) > 1 and rets.std() > 0 else 0.0
    gross_win, gross_loss = wins.sum(), -losses.sum()
    by_regime: dict[str, dict] = {}
    for t in trades:
        b = by_regime.setdefault(t.regime, {"trades": 0, "wins": 0, "net_pnl": 0.0, "sum_r": 0.0})
        b["trades"] += 1
        b["wins"] += int(t.pnl > 0)
        b["net_pnl"] += float(t.pnl)
        b["sum_r"] += float(t.r_multiple)
    for b in by_regime.values():
        b["win_rate"] = b["wins"] / b["trades"]
        b["expectancy_r"] = b.pop("sum_r") / b["trades"]
        b["net_pnl"] = round(b["net_pnl"], 2)
    return {
        "trades": n,
        "win_rate": float(len(wins) / n) if n else 0.0,
        "net_pnl": round(float(pnls.sum()), 2) if n else 0.0,
        "return_pct": round(float((eq[-1] - start_equity) / start_equity * 100), 3),
        "max_drawdown_pct": round(float(dd * 100), 3),
        "profit_factor": round(float(gross_win / gross_loss), 3) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0),
        "avg_win": round(float(wins.mean()), 2) if len(wins) else 0.0,
        "avg_loss": round(float(losses.mean()), 2) if len(losses) else 0.0,
        "expectancy": round(float(pnls.mean()), 2) if n else 0.0,
        "expectancy_r": round(float(rs.mean()), 4) if n else 0.0,
        "sharpe": round(sharpe, 3),
        "total_fees": round(float(sum(t.fees for t in trades)), 2),
        "avg_bars_held": round(float(np.mean([t.bars_held for t in trades])), 1) if n else 0.0,
        "by_regime": by_regime,
    }


def json_safe(d):
    """Replace inf/nan and numpy scalars for JSON transport."""
    if isinstance(d, np.generic):
        d = d.item()
    if isinstance(d, dict):
        return {k: json_safe(v) for k, v in d.items()}
    if isinstance(d, list):
        return [json_safe(v) for v in d]
    if isinstance(d, float) and (math.isinf(d) or math.isnan(d)):
        return None if math.isnan(d) else 999.0
    return d
