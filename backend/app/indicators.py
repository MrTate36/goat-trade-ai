"""Deterministic technical indicators (pandas/numpy only, no look-ahead).

Every function uses only data at or before each bar. Swing pivots are
*confirmed* `right` bars after they occur and are only exposed from the
confirmation bar onward, so backtests cannot peek into the future.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = up / dn.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.fillna(100.0).where(dn.notna())


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    m = ema(close, fast) - ema(close, slow)
    sig = m.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return pd.DataFrame({"macd": m, "signal": sig, "hist": m - sig})


def true_range(df: pd.DataFrame) -> pd.Series:
    pc = df["close"].shift()
    return pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return true_range(df).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def bollinger(close: pd.Series, n: int = 20, k: float = 2.0) -> pd.DataFrame:
    mid = sma(close, n)
    sd = close.rolling(n, min_periods=n).std(ddof=0)
    return pd.DataFrame({"mid": mid, "upper": mid + k * sd, "lower": mid - k * sd, "width": (2 * k * sd) / mid})


def vwap(df: pd.DataFrame, session: str = "D") -> pd.Series:
    """Session-anchored VWAP (resets each UTC day for intraday bars)."""
    tp = (df["high"] + df["low"] + df["close"]) / 3
    key = df.index.floor(session) if isinstance(df.index, pd.DatetimeIndex) else np.zeros(len(df))
    pv = (tp * df["volume"]).groupby(key).cumsum()
    vv = df["volume"].groupby(key).cumsum()
    return pv / vv.replace(0, np.nan)


def rolling_vwap(df: pd.DataFrame, n: int = 50) -> pd.Series:
    tp = (df["high"] + df["low"] + df["close"]) / 3
    return (tp * df["volume"]).rolling(n).sum() / df["volume"].rolling(n).sum()


def adx(df: pd.DataFrame, n: int = 14) -> pd.Series:
    up = df["high"].diff()
    dn = -df["low"].diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = true_range(df).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    pdi = 100 * pd.Series(plus_dm, index=df.index).ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / tr
    mdi = 100 * pd.Series(minus_dm, index=df.index).ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / tr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def volume_ratio(df: pd.DataFrame, n: int = 20) -> pd.Series:
    return df["volume"] / sma(df["volume"], n).shift(1)


def confirmed_swings(df: pd.DataFrame, left: int = 3, right: int = 3) -> pd.DataFrame:
    """Swing highs/lows, forward-filled from their confirmation bar.

    Returns columns: last_sh (most recent confirmed swing-high price), last_sl,
    prev_sh, prev_sl, new_sh/new_sl (bool: a swing was confirmed on this bar).
    """
    h, l = df["high"].to_numpy(), df["low"].to_numpy()
    n = len(df)
    last_sh = np.full(n, np.nan)
    last_sl = np.full(n, np.nan)
    prev_sh = np.full(n, np.nan)
    prev_sl = np.full(n, np.nan)
    new_sh = np.zeros(n, bool)
    new_sl = np.zeros(n, bool)
    csh = psh = csl = psl = np.nan
    for i in range(n):
        p = i - right  # candidate pivot, confirmed at bar i
        if p - left >= 0:
            win_h = h[p - left:i + 1]
            win_l = l[p - left:i + 1]
            if h[p] == win_h.max() and (win_h == h[p]).sum() == 1:
                psh, csh = csh, h[p]
                new_sh[i] = True
            if l[p] == win_l.min() and (win_l == l[p]).sum() == 1:
                psl, csl = csl, l[p]
                new_sl[i] = True
        last_sh[i], prev_sh[i], last_sl[i], prev_sl[i] = csh, psh, csl, psl
    return pd.DataFrame({"last_sh": last_sh, "prev_sh": prev_sh, "last_sl": last_sl, "prev_sl": prev_sl,
                         "new_sh": new_sh, "new_sl": new_sl}, index=df.index)


def market_regime(df: pd.DataFrame) -> pd.Series:
    """Classify each bar as trend_up / trend_down / range, crossed with high/low volatility.

    Uses only trailing data, so it is safe to use as a backtest conditioning label.
    """
    a = adx(df, 14)
    slope = ema(df["close"], 50).diff(10)
    natr = atr(df, 14) / df["close"]
    vol_hi = natr > natr.rolling(200, min_periods=50).median()
    trend = np.where(a > 22, np.where(slope > 0, "trend_up", "trend_down"), "range")
    out = pd.Series(trend, index=df.index) + np.where(vol_hi, "_highvol", "_lowvol")
    return out.where(a.notna() & natr.notna(), "unknown")
