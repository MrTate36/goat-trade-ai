"""Proposals (approve / reject / modify), positions, orders, account, mode, kill switch."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..approvals.service import ApprovalError, approve, expire_stale, reject, supersede, terms_of
from ..db import get_db
from ..execution.engine import ExecutionBlocked, execute_with_grant, kill_switch, reconcile
from ..marketdata.base import CATALOG, DataUnavailable
from ..marketdata.real import get_provider
from ..models import AuditLog, Order, Position, TradeProposal, User, as_utc
from ..risk.engine import TradeTerms, account_gates, estimate_costs, evaluate
from ..security.core import decrypt, verify_totp
from ..security.deps import current_user
from ..security.ratelimit import limiter
from ..services.account import broker_markets, get_risk_config, get_settings, live_broker_for, snapshot, venue_instrument

router = APIRouter(prefix="/api", tags=["trading"])


def proposal_dict(p: TradeProposal) -> dict:
    return {"id": p.id, "version": p.version, "parent_id": p.parent_id, "mode": p.mode, "symbol": p.symbol,
            "asset_class": p.asset_class, "timeframe": p.timeframe, "side": p.side, "order_type": p.order_type,
            "quantity": p.quantity, "entry_price": p.entry_price, "stop_loss": p.stop_loss, "take_profits": p.take_profits,
            "tp_allocation": p.tp_allocation, "est_costs": p.est_costs, "quality_score": p.quality_score,
            "terms_hash": p.terms_hash, "status": p.status, "status_reason": p.status_reason,
            "expires_at": as_utc(p.expires_at).isoformat(), "created_at": as_utc(p.created_at).isoformat(),
            "analysis": p.analysis, "explanation": p.explanation,
            "protective_orders": {"stop_loss": p.stop_loss, "take_profits": [
                {"price": tp, "fraction": f} for tp, f in zip(p.take_profits, p.tp_allocation)],
                "note": "Only these protective orders may execute automatically after approval."}}


@router.get("/proposals")
def list_proposals(status: str | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    expire_stale(db)
    q = select(TradeProposal).where(TradeProposal.user_id == user.id).order_by(TradeProposal.created_at.desc()).limit(100)
    if status:
        q = q.where(TradeProposal.status == status)
    return [proposal_dict(p) for p in db.execute(q).scalars()]


@router.get("/proposals/{pid}")
def get_proposal(pid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = db.get(TradeProposal, pid)
    if not p or p.user_id != user.id:
        raise HTTPException(404, "Not found")
    return proposal_dict(p)


class ApproveBody(BaseModel):
    terms_hash: str = Field(min_length=64, max_length=64)
    totp_code: str | None = None
    confirm: bool  # the UI must send an explicit confirmation flag


@router.post("/proposals/{pid}/approve", dependencies=[Depends(limiter("approve", 20, 60))])
def approve_proposal(pid: str, body: ApproveBody, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if body.confirm is not True:
        raise HTTPException(400, "Explicit confirmation required")
    s = get_settings(db, user.id)
    p = db.get(TradeProposal, pid)
    if not p or p.user_id != user.id:
        raise HTTPException(404, "Not found")
    require_totp = p.mode == "live" or s.require_totp_for_paper_approval
    try:
        grant = approve(db, user, pid, terms_hash=body.terms_hash, totp_code=body.totp_code,
                        client_ip=request.client.host if request.client else None, require_totp=require_totp)
    except ApprovalError as e:
        raise HTTPException(e.status, {"code": e.code, "message": e.message})
    # Hand the single-use grant to the (separate) execution engine, which re-validates everything.
    try:
        result = execute_with_grant(db, user, grant.token)
    except ExecutionBlocked as e:
        raise HTTPException(409, {"code": e.code, "message": e.message, "new_proposal_id": e.new_proposal_id})
    return {"ok": True, "execution": result}


class RejectBody(BaseModel):
    reason: str | None = Field(None, max_length=500)


@router.post("/proposals/{pid}/reject")
def reject_proposal(pid: str, body: RejectBody, user: User = Depends(current_user), db: Session = Depends(get_db)):
    try:
        p = reject(db, user, pid, body.reason)
    except ApprovalError as e:
        raise HTTPException(e.status, {"code": e.code, "message": e.message})
    return proposal_dict(p)


class ModifyBody(BaseModel):
    quantity: float | None = Field(None, gt=0)
    entry_price: float | None = Field(None, gt=0)
    stop_loss: float | None = Field(None, gt=0)
    take_profits: list[float] | None = Field(None, min_length=1, max_length=3)
    order_type: str | None = Field(None, pattern="^(market|limit)$")


@router.post("/proposals/{pid}/modify")
def modify_proposal(pid: str, body: ModifyBody, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Creates a NEW proposal version with the user's terms. It must be approved separately."""
    p = db.get(TradeProposal, pid)
    if not p or p.user_id != user.id:
        raise HTTPException(404, "Not found")
    if p.status != "pending_approval" or as_utc(p.expires_at) <= datetime.now(timezone.utc):
        raise HTTPException(409, "Only pending, unexpired proposals can be modified")
    s = get_settings(db, user.id)
    cfg = get_risk_config(s)
    inst = venue_instrument(db, user.id, p.mode, CATALOG[p.symbol])
    order_type = body.order_type or p.order_type
    entry = body.entry_price or p.entry_price
    try:
        quote = get_provider().get_quote(p.symbol)
    except DataUnavailable as e:
        raise HTTPException(503, f"Market data unavailable: {e}")
    if order_type == "market":
        entry = quote.ask if p.side == "buy" else quote.bid
    stop = body.stop_loss or p.stop_loss
    tps = body.take_profits or list(p.take_profits)
    alloc = list(p.tp_allocation)[:len(tps)]
    alloc = [a / sum(alloc) for a in alloc]
    qty = body.quantity or p.quantity
    if inst.lot_step >= 1 and abs(qty - round(qty)) > 1e-9:
        raise HTTPException(422, {"code": "BAD_QUANTITY", "message": "This broker needs a whole-number quantity for this asset"})
    terms = TradeTerms(p.symbol, p.asset_class, p.side, qty, entry, stop, tps, order_type)
    acct = snapshot(db, user.id, p.mode)
    decision = evaluate(terms, acct, cfg, inst, quote, approved_markets=s.approved_markets,
                        broker_markets=broker_markets(db, user.id, p.mode), reference_price=entry)
    if not decision.allowed:
        raise HTTPException(422, {"code": "RISK_BLOCKED", "violations": decision.to_dict()["violations"]})
    plan = dict(p.analysis)
    r = abs(entry - stop)
    costs = estimate_costs(terms, inst, quote)
    plan.update(entry=entry, stop_loss=stop, take_profits=tps, tp_allocation=alloc, quantity=qty, order_type=order_type,
                costs=costs, risk=decision.to_dict(), user_modified=True,
                risk_reward=[round(abs(tp - entry) / r, 2) for tp in tps],
                est_loss=round(qty * r + costs["total_est"], 2),
                est_profit=round(sum(qty * f * abs(tp - entry) for f, tp in zip(alloc, tps)) - costs["total_est"], 2))
    try:
        new = supersede(db, p, plan, actor="user", reason="Modified by user")
    except ApprovalError as e:
        raise HTTPException(e.status, {"code": e.code, "message": e.message})
    return proposal_dict(new)


# ------------------------------------------------------------------ account & positions


@router.get("/account")
def account(user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_settings(db, user.id)
    snap = snapshot(db, user.id, s.mode)
    cfg = get_risk_config(s)
    gates = account_gates(snap, cfg)
    return {**snap.to_dict(), "mode": s.mode, "live_enabled": bool(s.live_enabled_at), "kill_switch": s.kill_switch,
            "kill_switch_reason": s.kill_switch_reason, "gates": [g.message for g in gates],
            "data_source": get_provider().name, "simulated_data": getattr(get_provider(), "simulated", False)}


def position_dict(p: Position) -> dict:
    mark = None
    try:
        mark = get_provider().get_quote(p.symbol).mid
    except DataUnavailable:
        pass
    d = 1 if p.side == "long" else -1
    return {"id": p.id, "symbol": p.symbol, "asset_class": p.asset_class, "side": p.side, "mode": p.mode,
            "quantity": p.quantity, "initial_quantity": p.initial_quantity, "avg_entry": p.avg_entry, "mark": mark,
            "unrealized": (mark - p.avg_entry) * d * p.quantity if mark else None, "stop_loss": p.stop_loss,
            "take_profits": p.take_profits, "tp_filled": p.tp_filled, "realized_pnl": p.realized_pnl, "fees": p.fees,
            "status": p.status, "opened_at": as_utc(p.opened_at).isoformat(),
            "closed_at": as_utc(p.closed_at).isoformat() if p.closed_at else None, "exit_reason": p.exit_reason,
            "strategy": p.strategy, "proposal_id": p.proposal_id}


@router.get("/positions")
def positions(status: str = "open", user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(Position).where(Position.user_id == user.id, Position.status == status).order_by(Position.opened_at.desc()).limit(200)
    return [position_dict(p) for p in db.execute(q).scalars()]


@router.get("/orders")
def orders(user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc()).limit(200)
    return [{"id": o.id, "client_order_id": o.client_order_id, "broker": o.broker, "mode": o.mode, "role": o.role,
             "symbol": o.symbol, "side": o.side, "type": o.order_type, "quantity": o.quantity, "filled_qty": o.filled_qty,
             "avg_fill_price": o.avg_fill_price, "fees": o.fees, "status": o.status, "error": o.error,
             "created_at": as_utc(o.created_at).isoformat()} for o in db.execute(q).scalars()]


@router.get("/audit")
def audit_log(limit: int = 100, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ok, broken = audit.verify_chain(db)
    q = select(AuditLog).where(AuditLog.user_id == user.id).order_by(AuditLog.id.desc()).limit(min(limit, 500))
    return {"chain_valid": ok, "broken_at": broken, "entries": [
        {"id": a.id, "ts": as_utc(a.ts).isoformat(), "actor": a.actor, "action": a.action, "entity": a.entity,
         "payload": a.payload, "hash": a.hash[:16]} for a in db.execute(q).scalars()]}


# ------------------------------------------------------------------ mode, kill switch


class ModeBody(BaseModel):
    mode: str = Field(pattern="^(paper|live)$")
    totp_code: str | None = None
    confirmation_phrase: str | None = None


LIVE_PHRASE = "I UNDERSTAND THIS USES REAL MONEY"


@router.post("/mode")
def set_mode(body: ModeBody, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_settings(db, user.id)
    if body.mode == "live":
        if not user.totp_enabled:
            raise HTTPException(403, "Enable two-factor authentication before activating live trading")
        if not verify_totp(decrypt(user.totp_secret_enc), body.totp_code):
            raise HTTPException(403, "Invalid 2FA code")
        if body.confirmation_phrase != LIVE_PHRASE:
            raise HTTPException(400, f"Type the confirmation phrase exactly: {LIVE_PHRASE}")
        if live_broker_for(db, user.id) is None:
            raise HTTPException(400, "Connect a live broker account first")
        if getattr(get_provider(), "simulated", False):
            raise HTTPException(400, "Live trading requires a real market data feed (MARKET_DATA_PROVIDER=real)")
        s.live_enabled_at = datetime.now(timezone.utc)
    s.mode = body.mode
    # Pending proposals were sized for the other account - cancel them.
    for p in db.execute(select(TradeProposal).where(TradeProposal.user_id == user.id, TradeProposal.status == "pending_approval")).scalars():
        p.status, p.status_reason = "canceled", "Trading mode changed"
    db.commit()
    audit.record(db, "mode.changed", actor="user", user_id=user.id, payload={"mode": body.mode})
    return {"mode": s.mode}


class KillBody(BaseModel):
    flatten: bool = False
    reason: str = "Manual emergency stop"


@router.post("/kill-switch")
def activate_kill(body: KillBody, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return kill_switch(db, user, flatten=body.flatten, reason=body.reason)


@router.post("/kill-switch/release")
def release_kill(body: ModeBody | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_settings(db, user.id)
    if user.totp_enabled and (body is None or not verify_totp(decrypt(user.totp_secret_enc), body.totp_code)):
        raise HTTPException(403, "2FA code required to release the kill switch")
    s.kill_switch, s.kill_switch_reason = False, None
    db.commit()
    audit.record(db, "kill_switch.released", actor="user", user_id=user.id)
    return {"ok": True}


@router.post("/reconcile")
def run_reconcile(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return reconcile(db)


class HaltClear(BaseModel):
    acknowledge: bool


@router.post("/halt/clear")
def clear_halt(body: HaltClear, user: User = Depends(current_user), db: Session = Depends(get_db)):
    unknown = db.execute(select(Order).where(Order.user_id == user.id, Order.status == "unknown")).first()
    if unknown:
        raise HTTPException(409, "Unresolved orders remain - run reconciliation or resolve them with your broker first")
    if not body.acknowledge:
        raise HTTPException(400, "Acknowledge required")
    s = get_settings(db, user.id)
    s.trading_halted, s.halt_reason = False, None
    db.commit()
    audit.record(db, "trading.halt_cleared", actor="user", user_id=user.id)
    return {"ok": True}


__all__ = ["router", "terms_of"]


class DrillIn(BaseModel):
    symbol: str = "BTC/USD"
    timeframe: str = "15m"


@router.post("/proposals/drill")
def approval_drill(body: DrillIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """PAPER + SIMULATED ONLY: create a clearly-labelled practice proposal so the approval workflow can be
    exercised even when the scanner (correctly) finds no qualified setup. Full risk checks still apply."""
    from ..approvals.service import create_proposal
    from ..marketdata.base import closed_bars
    from ..news.service import volatility_shock
    from ..signals.plan import build_plan

    s = get_settings(db, user.id)
    prov = get_provider()
    if s.mode != "paper" or s.paper_broker != "internal" or not getattr(prov, "simulated", False):
        raise HTTPException(403, "Drills are only available in paper mode on simulated data with the built-in simulator")
    if body.symbol not in CATALOG:
        raise HTTPException(400, "Unknown symbol")
    cfg = get_risk_config(s)
    inst = venue_instrument(db, user.id, "paper", CATALOG[body.symbol])
    df = closed_bars(prov.get_bars(body.symbol, body.timeframe, 600), body.timeframe)
    quote = prov.get_quote(body.symbol)
    acct = snapshot(db, user.id, "paper")
    plan = build_plan(symbol=body.symbol, inst=inst, timeframe=body.timeframe, df=df, htf_df=None, direction=1,
                      contributors=[], opposing=[], quote=quote, acct=acct, cfg=cfg, vol_shock=volatility_shock(df),
                      upcoming_events=[])
    plan["drill"] = True
    plan["strategy_titles"] = ["APPROVAL DRILL (no strategy confirmation)"]
    plan["technical_explanation"] = ["Practice proposal generated on request to test the approval workflow. "
                                     "It did NOT pass the scanner's confirmation or quality requirements."]
    plan["failure_reasons"].insert(0, "DRILL: not a recommendation - no qualified strategy confirmed this setup")
    terms = TradeTerms(body.symbol, inst.asset_class, "buy", plan["quantity"], plan["entry"], plan["stop_loss"],
                       plan["take_profits"], "market")
    decision = evaluate(terms, acct, cfg, inst, quote, approved_markets=s.approved_markets,
                        broker_markets=broker_markets(db, user.id, "paper"))
    plan["risk"] = decision.to_dict()
    if not decision.allowed:
        raise HTTPException(422, {"code": "RISK_BLOCKED", "violations": plan["risk"]["violations"]})
    p = create_proposal(db, user_id=user.id, mode="paper", plan=plan, dedupe_key=f"drill|{body.symbol}")
    if p is None:
        raise HTTPException(409, "A drill for this symbol is already pending")
    audit.record(db, "proposal.drill_created", actor="user", user_id=user.id, entity=p.id)
    return proposal_dict(p)
