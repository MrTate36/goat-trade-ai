"""Backtesting, walk-forward results, strategy configuration and improvement suggestions."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..backtest.engine import CostModel, json_safe, run_backtest
from ..backtest.walkforward import QUALIFY, clear_cache, walk_forward
from ..db import get_db
from ..marketdata.base import CATALOG, TIMEFRAMES, DataUnavailable, closed_bars
from ..marketdata.real import get_provider
from ..models import BacktestRun, StrategyChangeProposal, StrategyConfig, User
from ..security.deps import current_user
from ..services.improvements import current_params, decide, generate_suggestions
from ..strategies.library import STRATEGIES

router = APIRouter(prefix="/api/research", tags=["research"])


@router.get("/strategies")
def strategies(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = {r.name: r for r in db.execute(select(StrategyConfig)).scalars()}
    return [{"name": s.name, "title": s.title, "family": s.family, "defaults": s.defaults, "grid": s.grid,
             "params": current_params(db, s.name), "enabled": rows[s.name].enabled if s.name in rows else True,
             "version": rows[s.name].version if s.name in rows else 1} for s in STRATEGIES.values()]


class Toggle(BaseModel):
    enabled: bool


@router.put("/strategies/{name}")
def toggle_strategy(name: str, body: Toggle, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if name not in STRATEGIES:
        raise HTTPException(404, "Unknown strategy")
    row = db.get(StrategyConfig, name) or StrategyConfig(name=name, params={})
    row.enabled = body.enabled
    db.add(row)
    db.commit()
    audit.record(db, "strategy.toggled", actor="user", user_id=user.id, payload={"strategy": name, "enabled": body.enabled})
    return {"ok": True}


class BacktestIn(BaseModel):
    symbol: str
    timeframe: str = "1h"
    strategy: str
    bars: int = 1500
    rr: float = 2.0
    risk_per_trade_pct: float = 0.5
    walk_forward: bool = True
    allow_short: bool = False


@router.post("/backtest")
def backtest(body: BacktestIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if body.strategy not in STRATEGIES or body.symbol not in CATALOG or body.timeframe not in TIMEFRAMES:
        raise HTTPException(400, "Unknown strategy/symbol/timeframe")
    try:
        df = closed_bars(get_provider().get_bars(body.symbol, body.timeframe, min(max(body.bars, 500), 5000)), body.timeframe)
    except DataUnavailable as e:
        raise HTTPException(503, str(e))
    inst = CATALOG[body.symbol]
    costs = CostModel(fee_bps=inst.fee_bps or 0.5, spread_bps=inst.typical_spread_bps, slippage_bps=2.0)
    strat = STRATEGIES[body.strategy]
    params = current_params(db, body.strategy)
    full = run_backtest(df, strat, params, costs=costs, rr=body.rr, risk_per_trade=body.risk_per_trade_pct / 100,
                        timeframe=body.timeframe, allow_short=body.allow_short, start=200)
    out = {"symbol": body.symbol, "timeframe": body.timeframe, "strategy": body.strategy, "params": params,
           "data_source": df.attrs.get("source"), "simulated": df.attrs.get("simulated", False),
           "costs": costs.__dict__, "full_period": full.to_dict(include_trades=True),
           "note": "Full-period results are in-sample for the default parameters; rely on walk-forward out-of-sample numbers."}
    if body.walk_forward:
        wf = walk_forward(df, strat, costs=costs, timeframe=body.timeframe, rr=body.rr, allow_short=body.allow_short,
                          current_params=params)
        out["walk_forward"] = wf.to_dict()
        out["qualification_rules"] = QUALIFY
    db.add(BacktestRun(symbol=body.symbol, timeframe=body.timeframe, strategy=body.strategy, params=params,
                       data_source=str(df.attrs.get("source")), metrics=json_safe(full.metrics)))
    db.commit()
    return json_safe(out)


@router.get("/leaderboard")
def leaderboard(symbol: str = "SPY", timeframe: str = "1h", user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Walk-forward OOS performance of every strategy on one market."""
    try:
        df = closed_bars(get_provider().get_bars(symbol, timeframe, 1500), timeframe)
    except DataUnavailable as e:
        raise HTTPException(503, str(e))
    inst = CATALOG[symbol]
    costs = CostModel(fee_bps=inst.fee_bps or 0.5, spread_bps=inst.typical_spread_bps)
    rows = []
    for s in STRATEGIES.values():
        wf = walk_forward(df, s, costs=costs, timeframe=timeframe, current_params=current_params(db, s.name), allow_short=True)
        rows.append({"strategy": s.name, "title": s.title, "family": s.family, "qualified": wf.qualified,
                     "reasons": wf.reasons, "oos": wf.default_oos, "in_sample": wf.in_sample})
    rows.sort(key=lambda r: r["oos"]["expectancy_r"], reverse=True)
    return json_safe({"symbol": symbol, "timeframe": timeframe, "simulated": df.attrs.get("simulated", False), "rows": rows})


class SuggestIn(BaseModel):
    symbols: list[str] = ["SPY", "AAPL", "BTC/USD"]
    timeframe: str = "1h"


@router.post("/suggestions/generate")
def suggest(body: SuggestIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    created = generate_suggestions(db, [s for s in body.symbols if s in CATALOG], body.timeframe)
    return {"created": len(created)}


@router.get("/suggestions")
def suggestions(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.execute(select(StrategyChangeProposal).order_by(StrategyChangeProposal.created_at.desc()).limit(50)).scalars()
    return [json_safe({"id": r.id, "strategy": r.strategy, "current": r.current_params, "proposed": r.proposed_params,
                       "evidence": {k: v for k, v in r.evidence.items() if k != "per_symbol"}, "rationale": r.rationale,
                       "status": r.status, "created_at": r.created_at.isoformat()}) for r in rows]


class Decision(BaseModel):
    approve: bool


@router.post("/suggestions/{sid}/decide")
def decide_suggestion(sid: str, body: Decision, user: User = Depends(current_user), db: Session = Depends(get_db)):
    try:
        sp = decide(db, sid, body.approve, user.id)
    except ValueError as e:
        raise HTTPException(409, str(e))
    clear_cache()
    return {"id": sp.id, "status": sp.status}
