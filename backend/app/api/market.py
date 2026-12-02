"""Market data, chart overlays, heatmap, scanner feed, news and economic calendar."""
from __future__ import annotations

import math
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import audit, indicators as ind
from ..db import get_db
from ..marketdata.base import CATALOG, TIMEFRAMES, DataUnavailable
from ..marketdata.real import get_provider
from ..models import EconomicEvent, User, as_utc
from ..news.service import news_for, upcoming_events, volatility_shock
from ..security.deps import current_user
from ..signals.scanner import STATE, feed_for, run_scan

router = APIRouter(prefix="/api/market", tags=["market"])


def _clean(xs):
    return [None if (x is None or (isinstance(x, float) and math.isnan(x))) else round(float(x), 8) for x in xs]


@router.get("/instruments")
def instruments(user: User = Depends(current_user)):
    p = get_provider()
    avail = set(p.symbols())
    return [{"symbol": i.symbol, "name": i.name, "asset_class": i.asset_class, "available": i.symbol in avail}
            for i in CATALOG.values()]


@router.get("/health")
def health(user: User = Depends(current_user)):
    h = get_provider().health()
    return {"ok": h.ok, "source": h.source, "simulated": h.simulated, "detail": h.detail}


@router.get("/bars")
def bars(symbol: str, timeframe: str = "1h", limit: int = 300, user: User = Depends(current_user)):
    if timeframe not in TIMEFRAMES:
        raise HTTPException(400, "bad timeframe")
    try:
        df = get_provider().get_bars(symbol, timeframe, max(limit, 250))
    except DataUnavailable as e:
        raise HTTPException(503, str(e))
    bb = ind.bollinger(df["close"])
    out = df.tail(limit)
    sl = slice(-len(out), None)
    return {
        "symbol": symbol, "timeframe": timeframe, "source": df.attrs.get("source"), "simulated": df.attrs.get("simulated", False),
        "time": [int(t.timestamp()) for t in out.index],
        "open": _clean(out["open"]), "high": _clean(out["high"]), "low": _clean(out["low"]), "close": _clean(out["close"]),
        "volume": _clean(out["volume"]),
        "ema20": _clean(ind.ema(df["close"], 20)[sl]), "ema50": _clean(ind.ema(df["close"], 50)[sl]),
        "ema200": _clean(ind.ema(df["close"], 200)[sl]), "vwap": _clean(ind.vwap(df)[sl]),
        "bb_upper": _clean(bb["upper"][sl]), "bb_lower": _clean(bb["lower"][sl]),
        "rsi": _clean(ind.rsi(df["close"])[sl]), "macd_hist": _clean(ind.macd(df["close"])["hist"][sl]),
        "volatility": volatility_shock(df),
    }


@router.get("/quotes")
def quotes(symbols: str, user: User = Depends(current_user)):
    out = {}
    for s in symbols.split(",")[:50]:
        try:
            out[s] = get_provider().get_quote(s).to_dict()
        except DataUnavailable as e:
            out[s] = {"error": str(e)}
    return out


@router.get("/heatmap")
def heatmap(timeframe: str = "1d", user: User = Depends(current_user)):
    p = get_provider()
    out = []
    for sym, inst in CATALOG.items():
        try:
            df = p.get_bars(sym, timeframe, 60)
            chg = (df["close"].iloc[-1] / df["close"].iloc[-2] - 1) * 100
            out.append({"symbol": sym, "asset_class": inst.asset_class, "change_pct": round(float(chg), 3),
                        "price": float(df["close"].iloc[-1]), "simulated": df.attrs.get("simulated", False)})
        except DataUnavailable:
            continue
    return out


@router.get("/scanner")
def scanner_feed(user: User = Depends(current_user)):
    return {"state": STATE, "feed": feed_for(user.id)}


@router.post("/scanner/run")
def scanner_run(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return run_scan(db)


@router.get("/news")
def news(symbol: str | None = None, user: User = Depends(current_user)):
    return news_for(symbol)


@router.get("/sentiment")
def sentiment(symbol: str | None = None, user: User = Depends(current_user)):
    from ..ai.llm import headline_sentiment

    n = news_for(symbol)
    if not n["items"]:
        return {"available": False, "reason": "No real news source connected" if not n["connected"] else "No recent headlines"}
    s = headline_sentiment([i["headline"] for i in n["items"]])
    return {"available": bool(s), **(s or {"reason": "AI not configured"}), "headline_count": len(n["items"])}


@router.get("/calendar")
def calendar(hours: int = 168, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return [{"id": e.id, "ts": as_utc(e.ts).isoformat(), "title": e.title, "country": e.country, "impact": e.impact,
             "category": e.category, "symbols": e.symbols, "source": e.source} for e in upcoming_events(db, hours)]


class EventIn(BaseModel):
    ts: datetime
    title: str = Field(max_length=255)
    country: str = Field(max_length=8)
    impact: str = Field(pattern="^(low|medium|high)$")
    category: str = "other"
    symbols: list[str] = []


@router.post("/calendar")
def add_event(body: EventIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ts = body.ts if body.ts.tzinfo else body.ts.replace(tzinfo=__import__("datetime").timezone.utc)
    e = EconomicEvent(ts=ts, title=body.title, country=body.country.upper(), impact=body.impact, category=body.category,
                      symbols=body.symbols, source="manual", created_by=user.id)
    db.add(e)
    db.commit()
    audit.record(db, "calendar.event_added", actor="user", user_id=user.id, entity=e.id, payload=body.model_dump(mode="json"))
    return {"id": e.id}


@router.delete("/calendar/{eid}")
def delete_event(eid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = db.get(EconomicEvent, eid)
    if not e or e.source != "manual":
        raise HTTPException(404, "Not found")
    db.delete(e)
    db.commit()
    return {"ok": True}
