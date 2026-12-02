"""Market data contracts shared by every provider (simulated or real)."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol

import pandas as pd

TIMEFRAMES: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}
# Next higher timeframe used for trend-alignment confirmation.
HIGHER_TF = {"1m": "15m", "5m": "1h", "15m": "1h", "30m": "4h", "1h": "4h", "4h": "1d", "1d": "1d"}


@dataclass(frozen=True)
class Instrument:
    symbol: str
    asset_class: str  # stock | etf | crypto | forex | commodity | futures | options
    name: str
    tick: float = 0.01
    lot_step: float = 1.0  # minimum quantity increment
    typical_spread_bps: float = 2.0
    fee_bps: float = 0.0  # commission estimate used by risk/backtests
    fractional: bool = False
    currency_tags: tuple[str, ...] = ("US",)  # for economic-event blackout matching


CATALOG: dict[str, Instrument] = {i.symbol: i for i in [
    Instrument("AAPL", "stock", "Apple Inc.", typical_spread_bps=1.0, fractional=True, lot_step=0.001),
    Instrument("MSFT", "stock", "Microsoft Corp.", typical_spread_bps=1.0, fractional=True, lot_step=0.001),
    Instrument("NVDA", "stock", "NVIDIA Corp.", typical_spread_bps=1.5, fractional=True, lot_step=0.001),
    Instrument("TSLA", "stock", "Tesla Inc.", typical_spread_bps=2.0, fractional=True, lot_step=0.001),
    Instrument("AMZN", "stock", "Amazon.com Inc.", typical_spread_bps=1.5, fractional=True, lot_step=0.001),
    Instrument("SPY", "etf", "SPDR S&P 500 ETF", typical_spread_bps=0.5, fractional=True, lot_step=0.001),
    Instrument("QQQ", "etf", "Invesco QQQ Trust", typical_spread_bps=0.6, fractional=True, lot_step=0.001),
    Instrument("GLD", "etf", "SPDR Gold Shares", typical_spread_bps=1.0, fractional=True, lot_step=0.001),
    Instrument("BTC/USD", "crypto", "Bitcoin", typical_spread_bps=4.0, fee_bps=15.0, fractional=True, lot_step=0.0001, currency_tags=("US", "CRYPTO")),
    Instrument("ETH/USD", "crypto", "Ethereum", typical_spread_bps=5.0, fee_bps=15.0, fractional=True, lot_step=0.001, currency_tags=("US", "CRYPTO")),
    Instrument("SOL/USD", "crypto", "Solana", typical_spread_bps=8.0, fee_bps=15.0, fractional=True, lot_step=0.01, currency_tags=("US", "CRYPTO")),
    Instrument("EUR/USD", "forex", "Euro / US Dollar", tick=0.00001, lot_step=1000, typical_spread_bps=0.8, currency_tags=("US", "EU")),
    Instrument("GBP/USD", "forex", "British Pound / US Dollar", tick=0.00001, lot_step=1000, typical_spread_bps=1.0, currency_tags=("US", "UK")),
    Instrument("USD/JPY", "forex", "US Dollar / Japanese Yen", tick=0.001, lot_step=1000, typical_spread_bps=1.0, currency_tags=("US", "JP")),
    Instrument("XAU/USD", "commodity", "Gold Spot", tick=0.01, lot_step=1, typical_spread_bps=2.5, currency_tags=("US",)),
    Instrument("ES", "futures", "E-mini S&P 500 (front month)", tick=0.25, lot_step=1, typical_spread_bps=0.3, fee_bps=0.5),
]}

SEED_PRICES = {
    "AAPL": 232.0, "MSFT": 455.0, "NVDA": 168.0, "TSLA": 318.0, "AMZN": 214.0, "SPY": 640.0, "QQQ": 560.0,
    "GLD": 330.0, "BTC/USD": 96000.0, "ETH/USD": 3400.0, "SOL/USD": 190.0, "EUR/USD": 1.085, "GBP/USD": 1.27,
    "USD/JPY": 151.0, "XAU/USD": 3550.0, "ES": 6450.0,
}


@dataclass
class Quote:
    symbol: str
    bid: float
    ask: float
    last: float
    ts: float  # epoch seconds of the data point
    source: str
    simulated: bool
    volume: float = 0.0

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> float:
        return (self.ask - self.bid) / self.mid * 10_000 if self.mid else float("inf")

    def age(self, now: float | None = None) -> float:
        return (now or time.time()) - self.ts

    def to_dict(self) -> dict:
        return {"symbol": self.symbol, "bid": self.bid, "ask": self.ask, "last": self.last, "ts": self.ts,
                "source": self.source, "simulated": self.simulated, "spread_bps": round(self.spread_bps, 3)}


class DataUnavailable(Exception):
    """Raised when the provider cannot return trustworthy data (outage, stale, unknown symbol)."""


@dataclass
class ProviderHealth:
    ok: bool
    source: str
    simulated: bool
    detail: str = ""
    last_update: float = field(default_factory=time.time)


class MarketDataProvider(Protocol):
    name: str
    simulated: bool

    def get_bars(self, symbol: str, timeframe: str, limit: int = 500) -> pd.DataFrame:
        """OHLCV DataFrame indexed by UTC timestamp (bar open), oldest first. Last row may be in-progress."""

    def get_quote(self, symbol: str) -> Quote: ...

    def health(self) -> ProviderHealth: ...

    def symbols(self) -> list[str]: ...


def closed_bars(df: pd.DataFrame, timeframe: str, now: float | None = None) -> pd.DataFrame:
    """Drop the in-progress bar so signals are only computed on completed candles."""
    if df.empty:
        return df
    now = now or time.time()
    last_open = df.index[-1].timestamp()
    if last_open + TIMEFRAMES[timeframe] > now:
        return df.iloc[:-1]
    return df
