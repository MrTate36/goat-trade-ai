"""Walk-forward validation and out-of-sample strategy qualification.

The history is cut into `folds + 1` contiguous segments. For each fold the
parameter grid is optimised on the in-sample window (all segments before it,
anchored) and the winner is traded *only* on the next unseen segment. The
concatenated out-of-sample trades are what qualify a strategy - in-sample
results are reported for transparency but never used to approve a strategy.
"""
from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass

import pandas as pd

from .. import indicators as ind
from ..strategies.library import STRATEGIES, Strategy
from .engine import BacktestResult, CostModel, Trade, compute_metrics, json_safe, run_backtest

# Minimum evidence before a strategy may contribute to a live recommendation.
QUALIFY = {"min_trades": 15, "min_profit_factor": 1.1, "min_expectancy_r": 0.0, "min_sharpe": 0.0}


@dataclass
class WalkForwardResult:
    strategy: str
    oos: dict
    in_sample: dict
    default_oos: dict
    chosen_params: list[dict]
    qualified: bool
    reasons: list[str]

    def to_dict(self) -> dict:
        return json_safe({"strategy": self.strategy, "oos": self.oos, "in_sample": self.in_sample,
                          "default_oos": self.default_oos, "chosen_params": self.chosen_params,
                          "qualified": self.qualified, "reasons": self.reasons})


def _grid(strategy: Strategy, max_combos: int = 9) -> list[dict]:
    if not strategy.grid:
        return [dict(strategy.defaults)]
    keys = list(strategy.grid)
    combos = [dict(zip(keys, v)) for v in itertools.product(*(strategy.grid[k] for k in keys))]
    return [{**strategy.defaults, **c} for c in combos[:max_combos]]


def _score(m: dict) -> float:
    if m["trades"] < 5:
        return -1e9
    return m["expectancy_r"] * min(m["trades"], 50) ** 0.5


def qualification(m: dict) -> tuple[bool, list[str]]:
    reasons = []
    if m["trades"] < QUALIFY["min_trades"]:
        reasons.append(f"only {m['trades']} out-of-sample trades (< {QUALIFY['min_trades']})")
    pf = m["profit_factor"] if m["profit_factor"] is not None else 0
    if pf < QUALIFY["min_profit_factor"]:
        reasons.append(f"OOS profit factor {pf:.2f} < {QUALIFY['min_profit_factor']}")
    if m["expectancy_r"] <= QUALIFY["min_expectancy_r"]:
        reasons.append(f"OOS expectancy {m['expectancy_r']:.3f}R not positive")
    if m["sharpe"] <= QUALIFY["min_sharpe"]:
        reasons.append(f"OOS Sharpe {m['sharpe']:.2f} not positive")
    return (not reasons), reasons


def walk_forward(df: pd.DataFrame, strategy: Strategy, *, folds: int = 4, costs: CostModel | None = None,
                 timeframe: str = "1h", rr: float = 2.0, allow_short: bool = True,
                 current_params: dict | None = None) -> WalkForwardResult:
    n = len(df)
    seg = n // (folds + 1)
    regimes = ind.market_regime(df)
    grid = _grid(strategy)
    sig_cache = {i: strategy.compute(df, p) for i, p in enumerate(grid)}
    cur = {**strategy.defaults, **(current_params or {})}
    cur_sig = strategy.compute(df, cur)
    common = dict(costs=costs, timeframe=timeframe, rr=rr, allow_short=allow_short, regimes=regimes)

    oos_trades: list[Trade] = []
    is_trades: list[Trade] = []
    default_trades: list[Trade] = []
    chosen: list[dict] = []
    oos_curve: list[float] = []
    for k in range(1, folds + 1):
        is_lo, is_hi, oos_hi = 0, k * seg, min((k + 1) * seg, n)
        best_i, best_s, best_res = 0, -1e18, None
        for i, p in enumerate(grid):
            r = run_backtest(df, strategy, p, start=max(is_lo, 200), end=is_hi, signals=sig_cache[i], **common)
            s = _score(r.metrics)
            if s > best_s:
                best_i, best_s, best_res = i, s, r
        chosen.append(grid[best_i])
        if best_res:
            is_trades.extend(best_res.trades)
        oos = run_backtest(df, strategy, grid[best_i], start=is_hi, end=oos_hi, signals=sig_cache[best_i], **common)
        oos_trades.extend(oos.trades)
        oos_curve.extend(oos.equity)
        dflt = run_backtest(df, strategy, cur, start=is_hi, end=oos_hi, signals=cur_sig, **common)
        default_trades.extend(dflt.trades)

    def _m(trades: list[Trade]) -> dict:
        eq = [100_000.0]
        for t in trades:
            eq.append(eq[-1] + t.pnl)
        m = compute_metrics(trades, eq, 100_000.0, timeframe)
        # Per-trade curve understates Sharpe frequency; report per-trade Sharpe instead.
        if len(trades) >= 5:  # Sharpe on fewer trades is meaningless
            import numpy as np
            r = np.array([t.r_multiple for t in trades])
            m["sharpe"] = round(float(r.mean() / r.std() * (len(r) ** 0.5)) if r.std() > 0 else 0.0, 3)
            m["sharpe_basis"] = "per-trade R, scaled by sqrt(N)"
        else:
            m["sharpe"] = 0.0
        return m

    oos_m, is_m, def_m = _m(oos_trades), _m(is_trades), _m(default_trades)
    ok, reasons = qualification(def_m)  # live trading uses the *current deployed* params
    return WalkForwardResult(strategy.name, oos_m, is_m, def_m, chosen, ok, reasons)


# ------------------------------------------------------------------ cache

_cache: dict[tuple[str, str, str], tuple[float, WalkForwardResult]] = {}
_clock = threading.Lock()
CACHE_TTL = {"1m": 900, "5m": 1800, "15m": 3600, "30m": 3600, "1h": 4 * 3600, "4h": 12 * 3600, "1d": 24 * 3600}


def cached_walk_forward(symbol: str, timeframe: str, df: pd.DataFrame, strategy: Strategy, *,
                        costs: CostModel, params: dict | None, allow_short: bool) -> WalkForwardResult:
    key = (symbol, timeframe, strategy.name + str(sorted((params or {}).items())) + str(allow_short))
    now = time.time()
    with _clock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL.get(timeframe, 3600):
            return hit[1]
    res = walk_forward(df, strategy, costs=costs, timeframe=timeframe, allow_short=allow_short, current_params=params)
    with _clock:
        _cache[key] = (now, res)
    return res


def clear_cache() -> None:
    with _clock:
        _cache.clear()


def all_strategies() -> list[Strategy]:
    return list(STRATEGIES.values())


__all__ = ["walk_forward", "cached_walk_forward", "qualification", "BacktestResult", "WalkForwardResult"]
