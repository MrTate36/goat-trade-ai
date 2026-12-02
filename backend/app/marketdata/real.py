"""Real market-data adapters (Alpaca for US equities/ETFs/crypto, OANDA for FX/metals).

Credentials come from server-side environment variables only. If a symbol is
not covered by a configured real provider, `DataUnavailable` is raised - the
platform never substitutes made-up data for a real feed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import pandas as pd

from .base import CATALOG, TIMEFRAMES, DataUnavailable, ProviderHealth, Quote

log = logging.getLogger(__name__)

ALPACA_TF = {"1m": "1Min", "5m": "5Min", "15m": "15Min", "30m": "30Min", "1h": "1Hour", "4h": "4Hour", "1d": "1Day"}
OANDA_TF = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30", "1h": "H1", "4h": "H4", "1d": "D"}


class AlpacaData:
    name = "ALPACA"
    simulated = False
    base = "https://data.alpaca.markets"

    def __init__(self, key_id: str, secret: str, feed: str = "iex") -> None:
        self._headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
        self.feed = feed
        self._client = httpx.Client(timeout=10.0, headers=self._headers)
        self._quotes: dict[str, Quote] = {}  # filled by the websocket stream
        self._last_error: str | None = None
        self._last_ok = 0.0

    def covers(self, symbol: str) -> bool:
        inst = CATALOG.get(symbol)
        return bool(inst and inst.asset_class in ("stock", "etf", "crypto"))

    def _get(self, path: str, params: dict) -> dict:
        try:
            r = self._client.get(self.base + path, params=params)
            r.raise_for_status()
            self._last_ok = time.time()
            self._last_error = None
            return r.json()
        except httpx.HTTPError as e:
            self._last_error = str(e)
            raise DataUnavailable(f"Alpaca data error: {e}") from e

    def get_bars(self, symbol: str, timeframe: str, limit: int = 500) -> pd.DataFrame:
        if not self.covers(symbol):
            raise DataUnavailable(f"{symbol} not covered by Alpaca")
        tf_s = TIMEFRAMES[timeframe]
        # Look back generously to cover nights/weekends, then keep the most recent `limit`.
        lookback = timedelta(seconds=tf_s * limit * (5 if tf_s < 86400 else 2))
        start = (datetime.now(timezone.utc) - lookback).isoformat()
        params = {"timeframe": ALPACA_TF[timeframe], "limit": limit, "start": start, "sort": "desc"}
        if CATALOG[symbol].asset_class == "crypto":
            data = self._get("/v1beta3/crypto/us/bars", {**params, "symbols": symbol})
            rows = data.get("bars", {}).get(symbol, [])
        else:
            data = self._get(f"/v2/stocks/{symbol}/bars", {**params, "feed": self.feed, "adjustment": "all"})
            rows = data.get("bars") or []
        if not rows:
            raise DataUnavailable(f"No bars returned for {symbol} {timeframe}")
        df = pd.DataFrame(rows).rename(columns={"t": "ts", "o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
        df.index = pd.to_datetime(df["ts"], utc=True)
        df = df[["open", "high", "low", "close", "volume"]].sort_index()
        df.attrs.update(source=self.name, simulated=False)
        return df

    def get_quote(self, symbol: str) -> Quote:
        q = self._quotes.get(symbol)
        if q and q.age() < 5:
            return q
        if not self.covers(symbol):
            raise DataUnavailable(f"{symbol} not covered by Alpaca")
        if CATALOG[symbol].asset_class == "crypto":
            d = self._get("/v1beta3/crypto/us/latest/quotes", {"symbols": symbol}).get("quotes", {}).get(symbol)
        else:
            d = self._get(f"/v2/stocks/{symbol}/quotes/latest", {"feed": self.feed}).get("quote")
        if not d or not d.get("ap") or not d.get("bp"):
            raise DataUnavailable(f"No quote for {symbol}")
        ts = pd.Timestamp(d["t"]).timestamp()
        q = Quote(symbol, bid=float(d["bp"]), ask=float(d["ap"]), last=(float(d["bp"]) + float(d["ap"])) / 2,
                  ts=ts, source=self.name, simulated=False)
        self._quotes[symbol] = q
        return q

    # ---------------------------------------------------------- websocket
    async def stream(self, symbols: list[str]) -> None:  # pragma: no cover - network
        """Real-time quotes over Alpaca's WebSocket; keeps `_quotes` warm."""
        import websockets

        stocks = [s for s in symbols if CATALOG[s].asset_class in ("stock", "etf")]
        url = f"wss://stream.data.alpaca.markets/v2/{self.feed}"
        while True:
            try:
                async with websockets.connect(url) as ws:
                    await ws.send(json.dumps({"action": "auth", "key": self._headers["APCA-API-KEY-ID"],
                                              "secret": self._headers["APCA-API-SECRET-KEY"]}))
                    await ws.send(json.dumps({"action": "subscribe", "quotes": stocks}))
                    async for raw in ws:
                        for m in json.loads(raw):
                            if m.get("T") == "q":
                                bid, ask = float(m["bp"]), float(m["ap"])
                                self._quotes[m["S"]] = Quote(m["S"], bid, ask, (bid + ask) / 2,
                                                             pd.Timestamp(m["t"]).timestamp(), self.name, False)
            except Exception as e:
                self._last_error = f"stream: {e}"
                log.warning("Alpaca stream error %s - reconnecting", e)
                await asyncio.sleep(5)

    def symbols(self) -> list[str]:
        return [s for s in CATALOG if self.covers(s)]

    def health(self) -> ProviderHealth:
        return ProviderHealth(self._last_error is None, self.name, False, self._last_error or "ok", self._last_ok)


class OandaData:
    name = "OANDA"
    simulated = False

    def __init__(self, token: str, account_id: str, practice: bool = True) -> None:
        self.base = "https://api-fxpractice.oanda.com" if practice else "https://api-fxtrade.oanda.com"
        self.account_id = account_id
        self._client = httpx.Client(timeout=10.0, headers={"Authorization": f"Bearer {token}"})
        self._last_error: str | None = None
        self._last_ok = 0.0

    @staticmethod
    def _inst(symbol: str) -> str:
        return symbol.replace("/", "_")

    def covers(self, symbol: str) -> bool:
        inst = CATALOG.get(symbol)
        return bool(inst and inst.asset_class in ("forex", "commodity") and "/" in symbol)

    def _get(self, path: str, params: dict) -> dict:
        try:
            r = self._client.get(self.base + path, params=params)
            r.raise_for_status()
            self._last_ok, self._last_error = time.time(), None
            return r.json()
        except httpx.HTTPError as e:
            self._last_error = str(e)
            raise DataUnavailable(f"OANDA data error: {e}") from e

    def get_bars(self, symbol: str, timeframe: str, limit: int = 500) -> pd.DataFrame:
        if not self.covers(symbol):
            raise DataUnavailable(f"{symbol} not covered by OANDA")
        d = self._get(f"/v3/instruments/{self._inst(symbol)}/candles",
                      {"granularity": OANDA_TF[timeframe], "count": min(limit, 5000), "price": "M"})
        rows = [{"ts": c["time"], "open": float(c["mid"]["o"]), "high": float(c["mid"]["h"]),
                 "low": float(c["mid"]["l"]), "close": float(c["mid"]["c"]), "volume": float(c["volume"])}
                for c in d.get("candles", [])]
        if not rows:
            raise DataUnavailable(f"No candles for {symbol}")
        df = pd.DataFrame(rows)
        df.index = pd.to_datetime(df.pop("ts"), utc=True)
        df.attrs.update(source=self.name, simulated=False)
        return df

    def get_quote(self, symbol: str) -> Quote:
        d = self._get(f"/v3/accounts/{self.account_id}/pricing", {"instruments": self._inst(symbol)})
        prices = d.get("prices") or []
        if not prices or not prices[0].get("tradeable", True):
            raise DataUnavailable(f"{symbol} not tradeable / no price")
        p = prices[0]
        bid, ask = float(p["bids"][0]["price"]), float(p["asks"][0]["price"])
        return Quote(symbol, bid, ask, (bid + ask) / 2, pd.Timestamp(p["time"]).timestamp(), self.name, False)

    def symbols(self) -> list[str]:
        return [s for s in CATALOG if self.covers(s)]

    def health(self) -> ProviderHealth:
        return ProviderHealth(self._last_error is None, self.name, False, self._last_error or "ok", self._last_ok)


class CompositeProvider:
    """Routes each symbol to the first real provider that covers it."""

    simulated = False

    def __init__(self, providers: list) -> None:
        self.providers = providers
        self.name = "+".join(p.name for p in providers)

    def _for(self, symbol: str):
        for p in self.providers:
            if p.covers(symbol):
                return p
        raise DataUnavailable(f"No connected real data provider covers {symbol}")

    def get_bars(self, symbol: str, timeframe: str, limit: int = 500) -> pd.DataFrame:
        return self._for(symbol).get_bars(symbol, timeframe, limit)

    def get_quote(self, symbol: str) -> Quote:
        return self._for(symbol).get_quote(symbol)

    def symbols(self) -> list[str]:
        return sorted({s for p in self.providers for s in p.symbols()})

    def health(self) -> ProviderHealth:
        hs = [p.health() for p in self.providers]
        bad = [h for h in hs if not h.ok]
        return ProviderHealth(not bad, self.name, False, "; ".join(f"{h.source}: {h.detail}" for h in hs))

    def tick(self) -> None:  # real providers are push/pull, nothing to advance
        pass


_provider = None
_plock = threading.Lock()


def build_from_env():
    """Construct the configured provider. MARKET_DATA_PROVIDER = simulated | real."""
    from ..config import settings
    from .simulated import SimulatedProvider

    if settings.market_data_provider != "real":
        return SimulatedProvider()
    providers = []
    if os.getenv("ALPACA_DATA_KEY_ID") and os.getenv("ALPACA_DATA_SECRET"):
        providers.append(AlpacaData(os.environ["ALPACA_DATA_KEY_ID"], os.environ["ALPACA_DATA_SECRET"],
                                    os.getenv("ALPACA_DATA_FEED", "iex")))
    if os.getenv("OANDA_DATA_TOKEN") and os.getenv("OANDA_ACCOUNT_ID"):
        providers.append(OandaData(os.environ["OANDA_DATA_TOKEN"], os.environ["OANDA_ACCOUNT_ID"],
                                   os.getenv("OANDA_PRACTICE", "true") == "true"))
    if not providers:
        raise RuntimeError("MARKET_DATA_PROVIDER=real but no ALPACA_DATA_* or OANDA_* credentials set")
    return CompositeProvider(providers)


def get_provider():
    global _provider
    with _plock:
        if _provider is None:
            _provider = build_from_env()
        return _provider


def set_provider(p) -> None:
    global _provider
    with _plock:
        _provider = p
