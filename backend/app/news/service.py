"""Economic calendar, news and volatility-event risk.

No news, events or sentiment are ever fabricated. Sources:
* `manual`   - events the account owner enters (e.g. FOMC dates from the Fed site).
* `finnhub`  - real economic calendar + company/crypto news when FINNHUB_API_KEY is set.
* `alpaca`   - real news headlines when ALPACA_DATA_KEY_ID/SECRET are set.
If nothing is connected, endpoints report `connected: false` and return empty lists.

Unexpected-volatility detection is computed from price data (ATR shock), which
is available for both simulated and real feeds (and labelled accordingly).
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import indicators as ind
from ..config import settings
from ..marketdata.base import CATALOG
from ..models import EconomicEvent, as_utc

log = logging.getLogger(__name__)

HIGH_IMPACT_KEYWORDS = {
    "fomc": "fomc", "fed interest rate": "rates", "interest rate decision": "rates", "federal funds": "rates",
    "cpi": "inflation", "inflation": "inflation", "pce": "inflation", "nonfarm": "employment",
    "non-farm": "employment", "unemployment rate": "employment", "gdp": "growth", "ecb": "rates", "boe": "rates",
    "boj": "rates", "powell": "fomc",
}
COUNTRY_TAGS = {"US": "US", "EU": "EU", "EMU": "EU", "DE": "EU", "FR": "EU", "UK": "UK", "GB": "UK", "JP": "JP"}


def categorize(title: str) -> str:
    t = title.lower()
    for k, cat in HIGH_IMPACT_KEYWORDS.items():
        if k in t:
            return cat
    return "other"


# ------------------------------------------------------------ calendar sync

def sync_finnhub_calendar(db: Session) -> int:  # pragma: no cover - network
    key = settings.finnhub_api_key
    if not key:
        return 0
    start = datetime.now(timezone.utc).date()
    end = start + timedelta(days=14)
    r = httpx.get("https://finnhub.io/api/v1/calendar/economic",
                  params={"from": str(start), "to": str(end), "token": key}, timeout=15)
    r.raise_for_status()
    rows = r.json().get("economicCalendar", [])
    db.query(EconomicEvent).filter(EconomicEvent.source == "finnhub", EconomicEvent.ts >= datetime.now(timezone.utc)).delete()
    n = 0
    for e in rows:
        impact = (e.get("impact") or "low").lower()
        if impact not in ("low", "medium", "high"):
            continue
        ts = datetime.fromisoformat(e["time"].replace(" ", "T")).replace(tzinfo=timezone.utc)
        db.add(EconomicEvent(ts=ts, title=e.get("event", "?"), country=COUNTRY_TAGS.get(e.get("country", ""), e.get("country", "")),
                             impact=impact, category=categorize(e.get("event", "")), source="finnhub"))
        n += 1
    db.commit()
    return n


def upcoming_events(db: Session, hours: int = 72) -> list[EconomicEvent]:
    now = datetime.now(timezone.utc)
    q = select(EconomicEvent).where(EconomicEvent.ts >= now - timedelta(hours=2),
                                    EconomicEvent.ts <= now + timedelta(hours=hours)).order_by(EconomicEvent.ts)
    return list(db.execute(q).scalars())


def blackout_reasons(db: Session, symbol: str, before_min: int, after_min: int, now: datetime | None = None) -> list[str]:
    """High-impact events whose window covers `now` and affect this symbol."""
    now = now or datetime.now(timezone.utc)
    inst = CATALOG.get(symbol)
    tags = set(inst.currency_tags) if inst else {"US"}
    q = select(EconomicEvent).where(EconomicEvent.ts >= now - timedelta(minutes=after_min),
                                    EconomicEvent.ts <= now + timedelta(minutes=before_min))
    out = []
    for e in db.execute(q).scalars():
        if e.symbols and symbol in e.symbols:
            out.append(f"{e.title} @ {as_utc(e.ts):%H:%M} UTC")
        elif e.impact == "high" and (e.country in tags or e.country == "GLOBAL"):
            out.append(f"{e.title} ({e.country}) @ {as_utc(e.ts):%H:%M} UTC")
    return out


# ------------------------------------------------------------ news

_news_cache: dict[str, tuple[float, dict]] = {}


def news_for(symbol: str | None = None, limit: int = 20) -> dict:
    """Real headlines only. Returns {connected, source, items}."""
    key = symbol or "_market"
    hit = _news_cache.get(key)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    result = {"connected": False, "source": None, "items": []}
    try:
        if os.getenv("ALPACA_DATA_KEY_ID") and os.getenv("ALPACA_DATA_SECRET"):
            params = {"limit": limit, "sort": "desc"}
            if symbol:
                params["symbols"] = symbol.replace("/", "")
            r = httpx.get("https://data.alpaca.markets/v1beta1/news", params=params, timeout=10,
                          headers={"APCA-API-KEY-ID": os.environ["ALPACA_DATA_KEY_ID"],
                                   "APCA-API-SECRET-KEY": os.environ["ALPACA_DATA_SECRET"]})
            r.raise_for_status()
            items = [{"headline": n["headline"], "source": n.get("source"), "url": n.get("url"),
                      "ts": n.get("created_at"), "symbols": n.get("symbols", [])} for n in r.json().get("news", [])]
            result = {"connected": True, "source": "alpaca", "items": items}
        elif settings.finnhub_api_key:
            if symbol and CATALOG.get(symbol) and CATALOG[symbol].asset_class in ("stock", "etf"):
                today = datetime.now(timezone.utc).date()
                r = httpx.get("https://finnhub.io/api/v1/company-news", timeout=10,
                              params={"symbol": symbol, "from": str(today - timedelta(days=3)), "to": str(today),
                                      "token": settings.finnhub_api_key})
            else:
                cat = "crypto" if symbol and CATALOG.get(symbol) and CATALOG[symbol].asset_class == "crypto" else "general"
                r = httpx.get("https://finnhub.io/api/v1/news", params={"category": cat, "token": settings.finnhub_api_key}, timeout=10)
            r.raise_for_status()
            items = [{"headline": n["headline"], "source": n.get("source"), "url": n.get("url"),
                      "ts": datetime.fromtimestamp(n.get("datetime", 0), timezone.utc).isoformat(), "symbols": [symbol] if symbol else []}
                     for n in r.json()[:limit]]
            result = {"connected": True, "source": "finnhub", "items": items}
    except httpx.HTTPError as e:
        result = {"connected": True, "source": "error", "items": [], "error": str(e)}
    _news_cache[key] = (time.time(), result)
    return result


# ------------------------------------------------------------ volatility shock

def volatility_shock(df) -> dict:
    """Flag abnormal volatility: latest true range vs trailing median ATR."""
    if len(df) < 60:
        return {"shock": False, "ratio": None}
    tr = ind.true_range(df)
    med = tr.rolling(50).median().iloc[-2]
    ratio = float(tr.iloc[-1] / med) if med else 0.0
    return {"shock": ratio > 3.0, "ratio": round(ratio, 2)}
