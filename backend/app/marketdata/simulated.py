"""SIMULATED market data provider.

Everything produced here is synthetic and labelled `simulated=True` / source
"SIMULATED". It exists so the whole platform (scanner, backtests, approvals,
paper execution) can be exercised end-to-end before a real data feed is
connected. It must never be presented as real market data.

Model: per-symbol regime-switching geometric Brownian motion with
volatility clustering. Each timeframe's history is generated deterministically
from (symbol, timeframe, bucket) and then anchored to the live simulated price
so the charts line up with the ticking quote.
"""
from __future__ import annotations

import hashlib
import threading
import time

import numpy as np
import pandas as pd

from .base import CATALOG, SEED_PRICES, TIMEFRAMES, DataUnavailable, ProviderHealth, Quote

ANNUAL_VOL = {"stock": 0.32, "etf": 0.18, "crypto": 0.65, "forex": 0.08, "commodity": 0.16, "futures": 0.18}
SECONDS_PER_YEAR = 365 * 86400


def _seed(*parts: object) -> int:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:12], 16)


class SimulatedProvider:
    name = "SIMULATED"
    simulated = True

    def __init__(self, seed: int = 7) -> None:
        self._seed = seed
        self._lock = threading.Lock()
        self._price: dict[str, float] = dict(SEED_PRICES)
        self._last_tick: dict[str, float] = {s: time.time() for s in SEED_PRICES}
        self._rng = np.random.default_rng(seed)
        self._cache: dict[tuple[str, str, int, int], pd.DataFrame] = {}
        self.outage = False  # test hook: simulate a feed outage
        self.freeze = False  # test hook: stop ticking -> quotes go stale

    # ------------------------------------------------------------------ live
    def tick(self) -> None:
        """Advance every simulated price by elapsed wall-clock time."""
        if self.freeze:
            return
        now = time.time()
        with self._lock:
            for sym, p in self._price.items():
                dt = max(now - self._last_tick[sym], 0.0)
                if dt <= 0:
                    continue
                vol = ANNUAL_VOL[CATALOG[sym].asset_class]
                z = self._rng.standard_normal()
                self._price[sym] = p * float(np.exp(-0.5 * vol**2 * dt / SECONDS_PER_YEAR + vol * np.sqrt(dt / SECONDS_PER_YEAR) * z * 3.0))
                self._last_tick[sym] = now

    def set_price(self, symbol: str, price: float) -> None:  # test hook
        with self._lock:
            self._price[symbol] = price
            self._last_tick[symbol] = time.time()

    def get_quote(self, symbol: str) -> Quote:
        if self.outage:
            raise DataUnavailable("Simulated feed outage")
        inst = CATALOG.get(symbol)
        if not inst:
            raise DataUnavailable(f"Unknown symbol {symbol}")
        with self._lock:
            p = self._price[symbol]
            ts = self._last_tick[symbol]
        half = p * inst.typical_spread_bps / 20_000
        return Quote(symbol, bid=p - half, ask=p + half, last=p, ts=ts, source=self.name, simulated=True)

    # ------------------------------------------------------------------ bars
    def _history(self, symbol: str, timeframe: str, n: int) -> pd.DataFrame:
        tf_s = TIMEFRAMES[timeframe]
        now = time.time()
        bucket = int(now // tf_s)
        key = (symbol, timeframe, bucket, n)
        if key in self._cache:
            return self._cache[key].copy()
        rng = np.random.default_rng(_seed(self._seed, symbol, timeframe, bucket // 50))
        inst = CATALOG[symbol]
        sigma = ANNUAL_VOL[inst.asset_class] * np.sqrt(tf_s / SECONDS_PER_YEAR)
        # Regime switching drift (trend up / trend down / range) + GARCH-ish vol clustering.
        regimes = np.repeat(rng.choice([-1.0, 0.0, 1.0], size=n // 60 + 2, p=[0.3, 0.35, 0.35]), 60)[:n]
        drift = regimes * sigma * 0.18
        vol = np.empty(n)
        v = 1.0
        shocks = rng.standard_normal(n)
        for i in range(n):
            v = 0.94 * v + 0.06 * (1.0 + 1.5 * abs(shocks[i - 1]) if i else 1.0)
            vol[i] = sigma * v
        rets = drift + vol * rng.standard_normal(n)
        log_close = np.cumsum(rets)
        log_close -= log_close[-1]  # anchor: last close == 1.0 (scaled later)
        close = np.exp(log_close)
        open_ = np.concatenate([[close[0] * np.exp(-rets[0])], close[:-1]])
        wick = np.abs(rng.standard_normal((2, n))) * vol * 0.6
        high = np.maximum(open_, close) * np.exp(wick[0])
        low = np.minimum(open_, close) / np.exp(wick[1])
        base_vol = 1_000_000 if inst.asset_class in ("stock", "etf") else 5_000
        volume = base_vol * np.exp(rng.normal(0, 0.35, n)) * (1 + 4 * np.abs(rets) / sigma / 3)
        idx = pd.to_datetime([(bucket - (n - 1) + i) * tf_s for i in range(n)], unit="s", utc=True)
        df = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=idx)
        self._cache = {k: v for k, v in self._cache.items() if k[2] >= bucket - 1}
        self._cache[key] = df
        return df.copy()

    def get_bars(self, symbol: str, timeframe: str, limit: int = 500) -> pd.DataFrame:
        if self.outage:
            raise DataUnavailable("Simulated feed outage")
        if symbol not in CATALOG:
            raise DataUnavailable(f"Unknown symbol {symbol}")
        if timeframe not in TIMEFRAMES:
            raise DataUnavailable(f"Unsupported timeframe {timeframe}")
        df = self._history(symbol, timeframe, limit)
        live = self.get_quote(symbol).last
        df[["open", "high", "low", "close"]] *= live
        # Current (in-progress) bar ends at live price.
        df.iloc[-1, df.columns.get_loc("close")] = live
        df.iloc[-1, df.columns.get_loc("high")] = max(df["high"].iloc[-1], live)
        df.iloc[-1, df.columns.get_loc("low")] = min(df["low"].iloc[-1], live)
        df.attrs["source"] = self.name
        df.attrs["simulated"] = True
        return df

    def symbols(self) -> list[str]:
        return list(CATALOG)

    def health(self) -> ProviderHealth:
        if self.outage:
            return ProviderHealth(False, self.name, True, "Simulated outage active")
        oldest = min(self._last_tick.values())
        return ProviderHealth(True, self.name, True, "Synthetic data - not real market prices", oldest)
