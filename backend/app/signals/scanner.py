"""AI Market Scanner.

For each enabled (symbol, timeframe):
  1. Pull bars from the connected feed and drop the in-progress candle.
  2. Evaluate all 16 strategies on the last closed bar.
  3. Keep only strategies that QUALIFIED in walk-forward out-of-sample testing
     on this symbol/timeframe with the currently deployed parameters.
  4. Require >= MIN_CONFIRMATIONS qualified strategies from >= MIN_FAMILIES
     independent families agreeing, with no qualified strategy disagreeing.
  5. Build a deterministic trade plan and run the full risk engine.
  6. Only if everything passes: create a proposal and request approval.
Nothing qualifies? Nothing is recommended. No trade is ever forced.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..backtest.engine import CostModel
from ..backtest.walkforward import cached_walk_forward
from ..config import settings
from ..marketdata.base import CATALOG, HIGHER_TF, TIMEFRAMES, DataUnavailable, closed_bars
from ..marketdata.real import get_provider
from ..models import StrategyConfig, TradeProposal, User
from ..news.service import blackout_reasons, upcoming_events, volatility_shock
from ..notifications.dispatcher import notify, proposal_message
from ..risk.engine import TradeTerms, account_gates, evaluate
from ..services import events
from ..services.account import broker_markets, get_risk_config, get_settings, snapshot, venue_instrument
from ..strategies.library import STRATEGIES
from .plan import build_plan

log = logging.getLogger(__name__)
MIN_CONFIRMATIONS = 3
MIN_FAMILIES = 2
BARS = 1500

FEED: deque = deque(maxlen=300)  # latest scanner observations for the dashboard
STATE = {"last_run": None, "duration_s": None, "scanned": 0, "status": "idle", "errors": []}
_run_lock = threading.Lock()


def strategy_params(db: Session) -> dict[str, dict]:
    rows = {r.name: r for r in db.execute(select(StrategyConfig)).scalars()}
    out = {}
    for name, s in STRATEGIES.items():
        r = rows.get(name)
        out[name] = {"enabled": r.enabled if r else True, "params": {**s.defaults, **((r.params if r else {}) or {})}}
    return out


def _bar_is_fresh(df, timeframe: str, asset_class: str, simulated: bool) -> bool:
    if df.empty:
        return False
    age = time.time() - df.index[-1].timestamp()
    limit = TIMEFRAMES[timeframe] * 3
    if asset_class in ("stock", "etf") and not simulated:
        limit = max(limit, 4 * 86400)  # allow weekends; quote freshness is checked separately
    return age <= limit + TIMEFRAMES[timeframe]


def analyze(symbol: str, timeframe: str, *, params: dict[str, dict], allow_short: bool, provider=None) -> dict:
    """Pure-ish analysis of one market: returns signal votes with OOS evidence (no DB writes)."""
    provider = provider or get_provider()
    inst = CATALOG[symbol]
    raw = provider.get_bars(symbol, timeframe, BARS)
    df = closed_bars(raw, timeframe)
    simulated = bool(raw.attrs.get("simulated", getattr(provider, "simulated", False)))
    if len(df) < 400:
        return {"status": "insufficient_data", "bars": len(df)}
    if not _bar_is_fresh(df, timeframe, inst.asset_class, simulated):
        return {"status": "stale_data"}
    costs = CostModel(fee_bps=inst.fee_bps or 0.5, spread_bps=inst.typical_spread_bps, slippage_bps=2.0)
    votes = []
    for name, strat in STRATEGIES.items():
        conf = params.get(name, {"enabled": True, "params": strat.defaults})
        if not conf["enabled"]:
            continue
        sig = strat.compute(df, conf["params"])
        last = int(sig["signal"].iloc[-1])
        if last == 0:
            continue
        wf = cached_walk_forward(symbol, timeframe, df, strat, costs=costs, params=conf["params"], allow_short=True)
        votes.append({"name": name, "title": strat.title, "family": strat.family, "direction": last,
                      "stop": float(sig["stop"].iloc[-1]), "qualified": wf.qualified, "oos": wf.default_oos,
                      "unqualified_reasons": wf.reasons, "reason": strat.describe(last, conf["params"])})
    return {"status": "ok", "df": df, "votes": votes, "simulated": simulated, "inst": inst}


def _pick_direction(votes: list[dict]) -> tuple[int, list[dict], list[str], str | None]:
    q = [v for v in votes if v["qualified"]]
    longs = [v for v in q if v["direction"] > 0]
    shorts = [v for v in q if v["direction"] < 0]
    if longs and shorts:
        return 0, [], [], "Qualified strategies disagree - standing aside"
    side = longs or shorts
    if not side:
        return 0, [], [], None
    d = side[0]["direction"]
    fams = {v["family"] for v in side}
    opposing = [v["title"] for v in votes if v["direction"] == -d and not v["qualified"]]
    if len(side) < MIN_CONFIRMATIONS or len(fams) < MIN_FAMILIES:
        return 0, side, opposing, f"Only {len(side)} qualified confirmation(s) across {len(fams)} family(ies) - need {MIN_CONFIRMATIONS}/{MIN_FAMILIES}"
    return d, side, opposing, None


def scan_user(db: Session, user: User) -> list[dict]:
    s = get_settings(db, user.id)
    cfg = get_risk_config(s)
    params = strategy_params(db)
    provider = get_provider()
    acct = snapshot(db, user.id, s.mode)
    gates = account_gates(acct, cfg)
    bmarkets = broker_markets(db, user.id, s.mode)
    upcoming = [f"{e.title} ({e.country}) {e.ts:%a %H:%M}" for e in upcoming_events(db, 24) if e.impact == "high"]
    results = []
    for symbol in s.watchlist:
        inst = CATALOG.get(symbol)
        if not inst:
            continue
        if inst.asset_class not in s.approved_markets or (bmarkets and inst.asset_class not in bmarkets):
            continue
        for tf in s.timeframes:
            obs = {"symbol": symbol, "timeframe": tf, "ts": datetime.now(timezone.utc).isoformat()}
            try:
                a = analyze(symbol, tf, params=params, allow_short=cfg.allow_short, provider=provider)
            except DataUnavailable as e:
                obs.update(status="data_unavailable", detail=str(e))
                results.append(obs)
                continue
            if a["status"] != "ok":
                obs.update(status=a["status"])
                results.append(obs)
                continue
            d, contributors, opposing, why_not = _pick_direction(a["votes"])
            obs["votes"] = [{k: v[k] for k in ("name", "title", "direction", "qualified")} for v in a["votes"]]
            obs["simulated"] = a["simulated"]
            if d == 0:
                obs.update(status="no_setup", detail=why_not or "No qualified signals on the last closed bar")
                results.append(obs)
                continue
            try:
                quote = provider.get_quote(symbol)
            except DataUnavailable as e:
                obs.update(status="data_unavailable", detail=str(e))
                results.append(obs)
                continue
            if quote.age() > settings.max_quote_staleness_s:
                obs.update(status="stale_data", detail=f"Quote {quote.age():.0f}s old")
                results.append(obs)
                continue
            htf = None
            if HIGHER_TF[tf] != tf:
                try:
                    htf = closed_bars(provider.get_bars(symbol, HIGHER_TF[tf], 300), HIGHER_TF[tf])
                except DataUnavailable:
                    htf = None
            plan = build_plan(symbol=symbol, inst=venue_instrument(db, user.id, s.mode, inst), timeframe=tf, df=a["df"], htf_df=htf, direction=d,
                              contributors=contributors, opposing=opposing, quote=quote, acct=acct, cfg=cfg,
                              vol_shock=volatility_shock(a["df"]), upcoming_events=upcoming)
            blackout = blackout_reasons(db, symbol, cfg.news_blackout_before_min, cfg.news_blackout_after_min)
            terms = TradeTerms(symbol, inst.asset_class, plan["side"], plan["quantity"], plan["entry"], plan["stop_loss"],
                               plan["take_profits"], plan["order_type"])
            decision = evaluate(terms, acct, cfg, inst, quote, approved_markets=s.approved_markets, broker_markets=bmarkets,
                                blackout=blackout, quality_score=plan["quality_score"])
            plan["risk"] = decision.to_dict()
            obs.update(direction=plan["direction"], score=plan["quality_score"], strategies=plan["strategies"],
                       entry=plan["entry"], stop=plan["stop_loss"], targets=plan["take_profits"])
            if not decision.allowed:
                obs.update(status="blocked", detail="; ".join(v.message for v in decision.violations if v.blocking))
                results.append(obs)
                continue
            p = _propose(db, user, s.mode, plan)
            obs.update(status="proposed" if p else "duplicate", proposal_id=p.id if p else None)
            results.append(obs)
    if gates:
        results.insert(0, {"symbol": "*", "timeframe": "*", "status": "account_gate",
                           "detail": "; ".join(g.message for g in gates), "ts": datetime.now(timezone.utc).isoformat()})
    return results


def _propose(db: Session, user: User, mode: str, plan: dict) -> TradeProposal | None:
    from ..approvals.service import create_proposal

    key = f"{plan['symbol']}|{plan['timeframe']}|{plan['side']}"
    p = create_proposal(db, user_id=user.id, mode=mode, plan=plan, dedupe_key=key)
    if p is None:
        return None
    title, body = proposal_message(plan, mode)
    notify(db, user.id, "approval_request", title, body, link_path=f"/?proposal={p.id}")
    events.publish(user.id, "proposal", {"id": p.id, "status": p.status})
    _explain_async(p.id)
    return p


def _explain_async(proposal_id: str) -> None:
    """Ask the LLM for a plain-English narrative. Numbers are never taken from it."""
    def run():
        from ..ai.llm import explain_proposal
        from ..db import SessionLocal

        db = SessionLocal()
        try:
            p = db.get(TradeProposal, proposal_id)
            if p:
                text = explain_proposal(p.analysis)
                if text:
                    p.explanation = text
                    db.commit()
                    events.publish(p.user_id, "proposal", {"id": p.id, "status": p.status})
        except Exception as e:  # pragma: no cover
            log.warning("explanation failed: %s", e)
        finally:
            db.close()

    threading.Thread(target=run, daemon=True).start()


def run_scan(db: Session) -> dict:
    if not _run_lock.acquire(blocking=False):
        return {"status": "already_running"}
    try:
        STATE["status"] = "running"
        t0 = time.time()
        n = 0
        errors = []
        for user in db.execute(select(User)).scalars():
            try:
                res = scan_user(db, user)
                n += len(res)
                for r in res:
                    r["user_id"] = user.id
                    FEED.appendleft(r)
                events.publish(user.id, "scan", {"count": len(res)})
            except Exception as e:  # keep scanning other users
                log.exception("scan failed")
                errors.append(str(e))
        STATE.update(last_run=datetime.now(timezone.utc).isoformat(), duration_s=round(time.time() - t0, 2),
                     scanned=n, status="idle", errors=errors[-5:])
        return dict(STATE)
    finally:
        _run_lock.release()


def feed_for(user_id: str, limit: int = 100) -> list[dict]:
    return [r for r in FEED if r.get("user_id") == user_id][:limit]


__all__ = ["run_scan", "scan_user", "analyze", "feed_for", "STATE", "timedelta"]
