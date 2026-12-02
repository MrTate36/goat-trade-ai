"""Strategy library.

Each strategy turns an OHLCV frame into per-bar signals evaluated **at the bar
close** (+1 long, -1 short, 0 none) plus a protective stop price. The exact same
code drives live scanning (last closed bar) and backtesting (every bar), so the
statistics we show describe the logic that generates live recommendations.

Families let the scanner demand *independent* confirmations: three momentum
oscillators agreeing is one opinion, not three.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import numpy as np
import pandas as pd

from .. import indicators as ind

# Families: structure (price-action / SMC), trend, momentum, mean_reversion, volume
FAMILIES = ("structure", "trend", "momentum", "mean_reversion", "volume")


@dataclass
class Strategy:
    name: str
    title: str
    family: str
    fn: Callable[[pd.DataFrame, dict], pd.DataFrame]
    defaults: dict = field(default_factory=dict)
    grid: dict = field(default_factory=dict)  # small walk-forward search space
    describe: Callable[[int, dict], str] = lambda d, p: ""

    def compute(self, df: pd.DataFrame, params: dict | None = None) -> pd.DataFrame:
        p = {**self.defaults, **(params or {})}
        out = self.fn(df, p)
        out["signal"] = out["signal"].fillna(0).astype(int)
        # Clamp stops to [0.5, 4] ATR from the close so sizing is sane.
        a = ind.atr(df, 14)
        c = df["close"]
        lo, hi = 0.5 * a, 4.0 * a
        dist = (c - out["stop"]).abs()
        dist = dist.clip(lower=lo, upper=hi)
        out["stop"] = np.where(out["signal"] > 0, c - dist, np.where(out["signal"] < 0, c + dist, np.nan))
        out.loc[a.isna(), "signal"] = 0
        return out[["signal", "stop"]]


def _frame(df: pd.DataFrame, long: pd.Series, short: pd.Series, long_stop, short_stop) -> pd.DataFrame:
    sig = np.where(long.fillna(False), 1, np.where(short.fillna(False), -1, 0))
    stop = np.where(sig > 0, long_stop, np.where(sig < 0, short_stop, np.nan))
    return pd.DataFrame({"signal": sig, "stop": stop}, index=df.index)


def _atr_stops(df: pd.DataFrame, mult: float):
    a = ind.atr(df, 14)
    return df["close"] - mult * a, df["close"] + mult * a


# --------------------------------------------------------------- structure / SMC

def smc_bos(df, p):
    sw = ind.confirmed_swings(df, p["swing"], p["swing"])
    c, pc = df["close"], df["close"].shift()
    hh_hl = (sw["last_sl"] > sw["prev_sl"])
    lh_ll = (sw["last_sh"] < sw["prev_sh"])
    long = (c > sw["last_sh"]) & (pc <= sw["last_sh"].shift()) & hh_hl
    short = (c < sw["last_sl"]) & (pc >= sw["last_sl"].shift()) & lh_ll
    a = ind.atr(df, 14)
    return _frame(df, long, short, sw["last_sl"] - 0.2 * a, sw["last_sh"] + 0.2 * a)


def _zone_retest(df, zones_fn, p):
    """Generic loop: zones_fn(i) may create a zone; signal when price retests an active zone."""
    n = len(df)
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    a = ind.atr(df, 14).to_numpy()
    sig = np.zeros(n, int)
    stop = np.full(n, np.nan)
    bull: list[tuple[int, float, float]] = []  # (created_idx, top, bottom)
    bear: list[tuple[int, float, float]] = []
    for i in range(n):
        if np.isnan(a[i]):
            continue
        bull = [z for z in bull if i - z[0] <= p["max_age"] and l[i - 1] > z[2]] if i else bull
        bear = [z for z in bear if i - z[0] <= p["max_age"] and h[i - 1] < z[1]] if i else bear
        for z in bull:
            if z[0] < i and l[i] <= z[1] and c[i] > z[2] and c[i] > o[i]:
                sig[i], stop[i] = 1, z[2] - 0.2 * a[i]
                break
        if sig[i] == 0:
            for z in bear:
                if z[0] < i and h[i] >= z[2] and c[i] < z[1] and c[i] < o[i]:
                    sig[i], stop[i] = -1, z[1] + 0.2 * a[i]
                    break
        nb, nr = zones_fn(i, o, h, l, c, a)
        if nb:
            bull.append((i, *nb))
        if nr:
            bear.append((i, *nr))
    return pd.DataFrame({"signal": sig, "stop": stop}, index=df.index)


def fvg(df, p):
    def zones(i, o, h, l, c, a):
        if i < 2:
            return None, None
        nb = (l[i], h[i - 2]) if l[i] - h[i - 2] > p["min_gap_atr"] * a[i] else None
        nr = (l[i - 2], h[i]) if l[i - 2] - h[i] > p["min_gap_atr"] * a[i] else None
        return nb, nr
    out = _zone_retest(df, zones, p)
    trend = ind.ema(df["close"], 50)
    out.loc[(out["signal"] > 0) & (df["close"] < trend), "signal"] = 0
    out.loc[(out["signal"] < 0) & (df["close"] > trend), "signal"] = 0
    return out


def order_block(df, p):
    def zones(i, o, h, l, c, a):
        k = p["impulse_bars"]
        if i < k + 1:
            return None, None
        j = i - k  # candidate OB candle
        move = c[i] - c[j]
        nb = nr = None
        if move > p["impulse_atr"] * a[i] and c[j] < o[j]:
            nb = (h[j], l[j])
        if -move > p["impulse_atr"] * a[i] and c[j] > o[j]:
            nr = (h[j], l[j])
        return nb, nr
    return _zone_retest(df, zones, p)


def supply_demand(df, p):
    def zones(i, o, h, l, c, a):
        if i < 2:
            return None, None
        base = (h[i - 1] - l[i - 1]) < p["base_atr"] * a[i]
        rally = (c[i] - o[i]) > p["leg_atr"] * a[i]
        drop = (o[i] - c[i]) > p["leg_atr"] * a[i]
        nb = (h[i - 1], l[i - 1]) if base and rally else None
        nr = (h[i - 1], l[i - 1]) if base and drop else None
        return nb, nr
    return _zone_retest(df, zones, p)


def liquidity_sweep(df, p):
    sw = ind.confirmed_swings(df, p["swing"], p["swing"])
    l, h, c, o = df["low"], df["high"], df["close"], df["open"]
    long = (l < sw["last_sl"]) & (c > sw["last_sl"]) & (c > o)
    short = (h > sw["last_sh"]) & (c < sw["last_sh"]) & (c < o)
    a = ind.atr(df, 14)
    return _frame(df, long, short, l - 0.2 * a, h + 0.2 * a)


def support_resistance(df, p):
    sw = ind.confirmed_swings(df, p["swing"], p["swing"])
    a = ind.atr(df, 14)
    l, h, c, o = df["low"], df["high"], df["close"], df["open"]
    sup = sw["last_sl"]
    res = sw["last_sh"]
    tested_sup = (sw["last_sl"] - sw["prev_sl"]).abs() < p["tol_atr"] * a  # double-tested level
    tested_res = (sw["last_sh"] - sw["prev_sh"]).abs() < p["tol_atr"] * a
    long = tested_sup & ((l - sup).abs() < p["tol_atr"] * a) & (c > sup) & (c > o)
    short = tested_res & ((h - res).abs() < p["tol_atr"] * a) & (c < res) & (c < o)
    return _frame(df, long, short, sup - 0.3 * a, res + 0.3 * a)


def fibonacci(df, p):
    sw = ind.confirmed_swings(df, p["swing"], p["swing"])
    c, o, l, h = df["close"], df["open"], df["low"], df["high"]
    e50, e200 = ind.ema(c, 50), ind.ema(c, 200)
    rng = sw["last_sh"] - sw["last_sl"]
    up = (e50 > e200) & (sw["last_sh"] > sw["prev_sh"]) & (rng > 0)
    dn = (e50 < e200) & (sw["last_sl"] < sw["prev_sl"]) & (rng > 0)
    lz_hi = sw["last_sh"] - p["lo"] * rng
    lz_lo = sw["last_sh"] - p["hi"] * rng
    sz_lo = sw["last_sl"] + p["lo"] * rng
    sz_hi = sw["last_sl"] + p["hi"] * rng
    long = up & (l <= lz_hi) & (l >= lz_lo - 0.1 * rng) & (c > o)
    short = dn & (h >= sz_lo) & (h <= sz_hi + 0.1 * rng) & (c < o)
    return _frame(df, long, short, sw["last_sh"] - 0.786 * rng, sw["last_sl"] + 0.786 * rng)


def breakout_retest(df, p):
    n, k = p["lookback"], p["retest_window"]
    a = ind.atr(df, 14)
    hh = df["high"].rolling(n).max().shift(1)
    ll = df["low"].rolling(n).min().shift(1)
    c, l, h = df["close"], df["low"], df["high"]
    broke_up = (c > hh)
    broke_dn = (c < ll)
    lvl_up = hh.where(broke_up).ffill(limit=k)
    lvl_dn = ll.where(broke_dn).ffill(limit=k)
    recent_up = broke_up.rolling(k).max().shift(1).fillna(0).astype(bool) & ~broke_up
    recent_dn = broke_dn.rolling(k).max().shift(1).fillna(0).astype(bool) & ~broke_dn
    long = recent_up & (l <= lvl_up + 0.2 * a) & (c > lvl_up)
    short = recent_dn & (h >= lvl_dn - 0.2 * a) & (c < lvl_dn)
    return _frame(df, long, short, lvl_up - 0.5 * a, lvl_dn + 0.5 * a)


# --------------------------------------------------------------- trend

def trend_following(df, p):
    c, l, h = df["close"], df["low"], df["high"]
    e20, e50, e200 = ind.ema(c, 20), ind.ema(c, 50), ind.ema(c, 200)
    strong = ind.adx(df, 14) > p["adx_min"]
    long = (c > e50) & (e50 > e200) & strong & (l <= e20) & (c > e20)
    short = (c < e50) & (e50 < e200) & strong & (h >= e20) & (c < e20)
    ls, ss = _atr_stops(df, p["atr_mult"])
    return _frame(df, long, short, ls, ss)


def ma_crossover(df, p):
    f, s = ind.ema(df["close"], p["fast"]), ind.ema(df["close"], p["slow"])
    diff = f - s
    long = (diff > 0) & (diff.shift() <= 0)
    short = (diff < 0) & (diff.shift() >= 0)
    ls, ss = _atr_stops(df, p["atr_mult"])
    return _frame(df, long, short, ls, ss)


def vwap_strategy(df, p):
    v = ind.vwap(df) if p["anchored"] else ind.rolling_vwap(df, 50)
    c = df["close"]
    vr = ind.volume_ratio(df, 20)
    slope = ind.ema(c, 20).diff(3)
    long = (c > v) & (c.shift() <= v.shift()) & (vr > p["vol_min"]) & (slope > 0)
    short = (c < v) & (c.shift() >= v.shift()) & (vr > p["vol_min"]) & (slope < 0)
    ls, ss = _atr_stops(df, p["atr_mult"])
    return _frame(df, long, short, ls, ss)


# --------------------------------------------------------------- momentum

def rsi_strategy(df, p):
    r = ind.rsi(df["close"], p["period"])
    trend = ind.ema(df["close"], 200)
    long = (r > p["oversold"]) & (r.shift() <= p["oversold"]) & (df["close"] > trend)
    short = (r < p["overbought"]) & (r.shift() >= p["overbought"]) & (df["close"] < trend)
    ls, ss = _atr_stops(df, p["atr_mult"])
    return _frame(df, long, short, ls, ss)


def macd_strategy(df, p):
    m = ind.macd(df["close"], p["fast"], p["slow"], p["signal"])
    x_up = (m["macd"] > m["signal"]) & (m["macd"].shift() <= m["signal"].shift())
    x_dn = (m["macd"] < m["signal"]) & (m["macd"].shift() >= m["signal"].shift())
    long = x_up & (m["macd"] < 0)
    short = x_dn & (m["macd"] > 0)
    ls, ss = _atr_stops(df, p["atr_mult"])
    return _frame(df, long, short, ls, ss)


# --------------------------------------------------------------- mean reversion

def bollinger_strategy(df, p):
    bb = ind.bollinger(df["close"], p["period"], p["k"])
    c = df["close"]
    long = (c.shift() < bb["lower"].shift()) & (c > bb["lower"])
    short = (c.shift() > bb["upper"].shift()) & (c < bb["upper"])
    ls, ss = _atr_stops(df, p["atr_mult"])
    return _frame(df, long, short, ls, ss)


def mean_reversion(df, p):
    c = df["close"]
    z = (c - ind.sma(c, p["period"])) / c.rolling(p["period"]).std(ddof=0)
    ranging = ind.adx(df, 14) < p["adx_max"]
    long = ranging & (z < -p["z"]) & (c > df["open"])
    short = ranging & (z > p["z"]) & (c < df["open"])
    ls, ss = _atr_stops(df, p["atr_mult"])
    return _frame(df, long, short, ls, ss)


# --------------------------------------------------------------- volume

def volume_breakout(df, p):
    n = p["lookback"]
    vr = ind.volume_ratio(df, 20)
    hh = df["high"].rolling(n).max().shift(1)
    ll = df["low"].rolling(n).min().shift(1)
    c = df["close"]
    long = (c > hh) & (vr > p["vol_mult"])
    short = (c < ll) & (vr > p["vol_mult"])
    ls, ss = _atr_stops(df, p["atr_mult"])
    return _frame(df, long, short, ls, ss)


STRATEGIES: dict[str, Strategy] = {s.name: s for s in [
    Strategy("smc_bos", "SMC Break of Structure", "structure", smc_bos, {"swing": 3}, {"swing": [2, 3, 5]},
             lambda d, p: "Close broke the last confirmed swing " + ("high after a higher-low sequence (bullish BOS)" if d > 0 else "low after a lower-high sequence (bearish BOS)")),
    Strategy("fvg", "Fair Value Gap Retest", "structure", fvg, {"min_gap_atr": 0.3, "max_age": 30}, {"min_gap_atr": [0.2, 0.3, 0.5]},
             lambda d, p: f"Price returned into an unfilled {'bullish' if d > 0 else 'bearish'} fair value gap and rejected it, in line with the 50-EMA trend"),
    Strategy("order_block", "Order Block Retest", "structure", order_block, {"impulse_bars": 3, "impulse_atr": 2.0, "max_age": 40}, {"impulse_atr": [1.5, 2.0, 2.5]},
             lambda d, p: f"Retest of a {'bullish' if d > 0 else 'bearish'} order block (last opposite candle before a >{p['impulse_atr']}xATR impulse)"),
    Strategy("liquidity_sweep", "Liquidity Sweep Reversal", "structure", liquidity_sweep, {"swing": 3}, {"swing": [2, 3, 5]},
             lambda d, p: "Wick swept " + ("sell-side liquidity below the last swing low and closed back above it" if d > 0 else "buy-side liquidity above the last swing high and closed back below it")),
    Strategy("support_resistance", "Support/Resistance Reaction", "structure", support_resistance, {"swing": 3, "tol_atr": 0.4}, {"tol_atr": [0.25, 0.4, 0.6]},
             lambda d, p: f"Rejection candle at a twice-tested {'support' if d > 0 else 'resistance'} level"),
    Strategy("supply_demand", "Supply/Demand Zone", "structure", supply_demand, {"base_atr": 0.7, "leg_atr": 1.3, "max_age": 50}, {"leg_atr": [1.0, 1.3, 1.8]},
             lambda d, p: f"Retest of a {'demand' if d > 0 else 'supply'} zone (tight base followed by a strong departure leg)"),
    Strategy("fibonacci", "Fibonacci Retracement", "structure", fibonacci, {"swing": 3, "lo": 0.5, "hi": 0.618}, {"lo": [0.382, 0.5], "hi": [0.618, 0.705]},
             lambda d, p: f"Pullback into the {p['lo']}-{p['hi']} Fibonacci zone of the last swing with trend alignment (50/200 EMA)"),
    Strategy("breakout_retest", "Breakout & Retest", "structure", breakout_retest, {"lookback": 20, "retest_window": 6}, {"lookback": [20, 30, 55]},
             lambda d, p: f"Recent {p['lookback']}-bar {'high' if d > 0 else 'low'} breakout was retested and held"),
    Strategy("trend_following", "Trend Following Pullback", "trend", trend_following, {"adx_min": 25, "atr_mult": 2.0}, {"adx_min": [20, 25, 30]},
             lambda d, p: f"Strong trend (ADX>{p['adx_min']}, 50/200 EMA stacked) with pullback to the 20 EMA"),
    Strategy("ma_crossover", "Moving Average Crossover", "trend", ma_crossover, {"fast": 20, "slow": 50, "atr_mult": 2.0}, {"fast": [10, 20], "slow": [50, 100]},
             lambda d, p: f"EMA {p['fast']} crossed {'above' if d > 0 else 'below'} EMA {p['slow']}"),
    Strategy("vwap", "VWAP Reclaim", "trend", vwap_strategy, {"anchored": True, "vol_min": 1.2, "atr_mult": 1.5}, {"vol_min": [1.0, 1.2, 1.5]},
             lambda d, p: f"Price {'reclaimed' if d > 0 else 'lost'} VWAP on {p['vol_min']}x+ relative volume"),
    Strategy("rsi", "RSI Reversal", "momentum", rsi_strategy, {"period": 14, "oversold": 30, "overbought": 70, "atr_mult": 1.5}, {"oversold": [25, 30, 35]},
             lambda d, p: f"RSI({p['period']}) crossed back {'above ' + str(p['oversold']) if d > 0 else 'below ' + str(p['overbought'])} with the 200-EMA trend"),
    Strategy("macd", "MACD Signal Cross", "momentum", macd_strategy, {"fast": 12, "slow": 26, "signal": 9, "atr_mult": 2.0}, {"fast": [8, 12], "slow": [21, 26]},
             lambda d, p: f"MACD crossed {'above' if d > 0 else 'below'} its signal line from {'below' if d > 0 else 'above'} zero"),
    Strategy("bollinger", "Bollinger Band Re-entry", "mean_reversion", bollinger_strategy, {"period": 20, "k": 2.0, "atr_mult": 1.5}, {"k": [2.0, 2.5]},
             lambda d, p: f"Close re-entered the Bollinger Bands from {'below the lower' if d > 0 else 'above the upper'} band"),
    Strategy("mean_reversion", "Z-Score Mean Reversion", "mean_reversion", mean_reversion, {"period": 20, "z": 2.0, "adx_max": 20, "atr_mult": 1.5}, {"z": [1.75, 2.0, 2.5]},
             lambda d, p: f"Price stretched {p['z']} std-devs from its {p['period']}-bar mean in a ranging market (ADX<{p['adx_max']})"),
    Strategy("volume_breakout", "Volume-Confirmed Breakout", "volume", volume_breakout, {"lookback": 20, "vol_mult": 2.0, "atr_mult": 2.0}, {"vol_mult": [1.5, 2.0, 2.5]},
             lambda d, p: f"{p['lookback']}-bar {'high' if d > 0 else 'low'} broken on {p['vol_mult']}x+ average volume"),
]}
