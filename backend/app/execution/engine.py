"""Order execution engine.

ISOLATION: this package must never import `app.ai` (enforced by a test). It
only accepts work in the form of a single-use approval grant, verified
server-side, and re-runs every safety check against *current* data before an
order leaves the building.

Write-ahead ordering: the Order row (with its deterministic client_order_id)
is committed BEFORE the broker call. If the process dies or the network fails
mid-call, reconciliation looks the order up at the broker by that id - it is
never blindly resubmitted, so duplicates cannot occur.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import audit
from ..approvals.service import ApprovalError, consume_grant, supersede
from ..brokers.base import BrokerError, BrokerUnavailable, OrderRequest, OrderStatus
from ..brokers.paper import get_paper_broker
from ..config import settings
from ..marketdata.base import CATALOG, DataUnavailable
from ..marketdata.real import get_provider
from ..models import Order, PaperAccount, PnlEvent, Position, TradeProposal, User
from ..news.service import blackout_reasons
from ..notifications.dispatcher import notify
from ..risk.engine import TradeTerms, evaluate, size_position
from ..services import events
from ..services.account import broker_for, broker_markets, get_risk_config, get_settings, snapshot

log = logging.getLogger(__name__)
_exec_lock = threading.Lock()  # serialise executions per process (risk checks see consistent state)


class ExecutionBlocked(Exception):
    def __init__(self, code: str, message: str, new_proposal_id: str | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.new_proposal_id = code, message, new_proposal_id


def _fail(db: Session, p: TradeProposal, status: str, reason: str) -> None:
    p.status, p.status_reason = status, reason
    db.commit()
    audit.record(db, f"execution.{status}", actor="execution", user_id=p.user_id, entity=p.id, payload={"reason": reason})
    events.publish(p.user_id, "proposal", {"id": p.id, "status": status, "reason": reason})


def _halt(db: Session, user_id: str, reason: str) -> None:
    s = get_settings(db, user_id)
    s.trading_halted, s.halt_reason = True, reason
    db.commit()
    audit.record(db, "trading.halted", actor="execution", user_id=user_id, payload={"reason": reason})
    notify(db, user_id, "risk_violation", "Trading halted", reason, link_path="/?tab=risk")


def execute_with_grant(db: Session, user: User, grant_token: str) -> dict:
    with _exec_lock:
        try:
            grant, p = consume_grant(db, grant_token, user.id)
        except ApprovalError as e:
            audit.record(db, "execution.grant_rejected", actor="execution", user_id=user.id, payload={"code": e.code})
            raise ExecutionBlocked(e.code, e.message) from e
        return _execute(db, user, p)


def _execute(db: Session, user: User, p: TradeProposal) -> dict:
    s = get_settings(db, user.id)
    cfg = get_risk_config(s)
    inst = CATALOG.get(p.symbol)
    if inst is None:
        _fail(db, p, "failed", "Unknown instrument")
        raise ExecutionBlocked("UNKNOWN_SYMBOL", "Unknown instrument")
    if p.mode != s.mode:
        _fail(db, p, "blocked", f"Account switched to {s.mode} mode after this {p.mode} proposal was approved")
        raise ExecutionBlocked("MODE_CHANGED", "Trading mode changed since approval - re-approval required")
    if p.mode == "live" and not s.live_enabled_at:
        _fail(db, p, "blocked", "Live trading is not activated")
        raise ExecutionBlocked("LIVE_DISABLED", "Live trading is not activated")

    # ---- fresh market data
    provider = get_provider()
    try:
        quote = provider.get_quote(p.symbol)
    except DataUnavailable as e:
        _fail(db, p, "blocked", f"Market data unavailable: {e}")
        raise ExecutionBlocked("DATA_UNAVAILABLE", f"Market data unavailable: {e}") from e
    if quote.age() > settings.max_quote_staleness_s:
        _fail(db, p, "blocked", f"Quote is stale ({quote.age():.0f}s old)")
        raise ExecutionBlocked("STALE_DATA", f"Market data is stale ({quote.age():.0f}s) - trading blocked")
    if p.mode == "live" and quote.simulated:
        _fail(db, p, "blocked", "Live orders cannot be placed from simulated market data")
        raise ExecutionBlocked("SIMULATED_DATA", "Live trading requires a real market data feed")

    # ---- risk re-validation against current account state
    acct = snapshot(db, user.id, p.mode)
    terms = TradeTerms(p.symbol, p.asset_class, p.side, p.quantity, p.entry_price, p.stop_loss, list(p.take_profits), p.order_type)
    blackout = blackout_reasons(db, p.symbol, cfg.news_blackout_before_min, cfg.news_blackout_after_min)
    decision = evaluate(terms, acct, cfg, inst, quote, approved_markets=s.approved_markets,
                        broker_markets=broker_markets(db, user.id, p.mode), blackout=blackout, reference_price=p.entry_price)
    if not decision.allowed:
        codes = {v.code for v in decision.violations if v.blocking}
        msg = "; ".join(v.message for v in decision.violations if v.blocking)
        # Price/size drift -> material change -> issue a NEW proposal that needs fresh approval.
        if codes <= {"SLIPPAGE", "MAX_RISK", "DAILY_HEADROOM", "MAX_POSITION_SIZE", "MAX_EXPOSURE", "BUYING_POWER", "MIN_RR"}:
            new = _reprice(db, p, quote, acct, cfg, inst, msg)
            if new is not None:
                notify(db, user.id, "approval_request", f"Re-approval needed: {p.symbol}",
                       f"Conditions changed before execution ({msg}). Updated terms require your approval.",
                       link_path=f"/?proposal={new.id}")
                raise ExecutionBlocked("REAPPROVAL_REQUIRED", f"Conditions changed: {msg}. A new proposal needs approval.", new.id)
        _fail(db, p, "blocked", msg)
        notify(db, user.id, "risk_violation", f"Order blocked: {p.symbol}", msg, link_path="/?tab=risk")
        raise ExecutionBlocked("RISK_BLOCKED", msg)

    # ---- write-ahead the order, then submit
    broker = broker_for(db, user.id, p.mode)
    cid = f"goat-{p.id[:24]}-v{p.version}"
    p.status = "executing"
    order = Order(user_id=user.id, proposal_id=p.id, client_order_id=cid, broker=broker.name, mode=p.mode, role="entry",
                  symbol=p.symbol, side=p.side, order_type=p.order_type, quantity=p.quantity,
                  limit_price=p.entry_price if p.order_type == "limit" else None, status="new")
    db.add(order)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ExecutionBlocked("DUPLICATE_ORDER", "An order for this approval already exists")
    audit.record(db, "order.write_ahead", actor="execution", user_id=user.id, entity=order.id,
                 payload={"client_order_id": cid, "proposal": p.id, "terms_hash": p.terms_hash})

    try:
        if p.mode == "live" and broker.supports_brackets:
            st = _submit_live_brackets(db, broker, p, order)
        else:
            st = broker.submit(OrderRequest(cid, p.symbol, p.side, p.quantity, p.order_type,
                                            limit_price=order.limit_price))
    except BrokerError as e:
        order.status, order.error = "rejected", str(e)
        _fail(db, p, "failed", f"Broker rejected order: {e}")
        notify(db, user.id, "risk_violation", f"Order rejected: {p.symbol}", str(e))
        raise ExecutionBlocked("BROKER_REJECTED", str(e)) from e
    except BrokerUnavailable as e:
        order.status, order.error = "unknown", str(e)
        p.status, p.status_reason = "unknown", "Broker did not confirm - reconciling"
        db.commit()
        _halt(db, user.id, f"Order {cid} state unknown after broker error ({e}). Trading halted until reconciled.")
        raise ExecutionBlocked("BROKER_UNAVAILABLE", "Broker did not confirm the order; trading halted until reconciled") from e

    apply_fill(db, order, st)
    db.refresh(p)
    return {"proposal": p.id, "order": order.id, "status": order.status, "filled_qty": order.filled_qty,
            "avg_fill_price": order.avg_fill_price}


def _submit_live_brackets(db: Session, broker, p: TradeProposal, entry_order: Order) -> OrderStatus:
    """Live brokers: one bracket per TP slice so every approved TP + the stop are real broker-side orders."""
    qtys = [round(p.quantity * f, 8) for f in p.tp_allocation]
    qtys[-1] = round(p.quantity - sum(qtys[:-1]), 8)
    statuses = []
    for k, (q, tp) in enumerate(zip(qtys, p.take_profits), start=1):
        if q <= 0:
            continue
        statuses.append(broker.submit(OrderRequest(f"{entry_order.client_order_id}-{k}", p.symbol, p.side, q, p.order_type,
                                                   limit_price=entry_order.limit_price, stop_loss=p.stop_loss, take_profit=tp)))
    filled = sum(s.filled_qty for s in statuses)
    px = (sum(s.filled_qty * (s.avg_fill_price or 0) for s in statuses) / filled) if filled else None
    status = "filled" if filled >= p.quantity - 1e-9 else ("partially_filled" if filled else "submitted")
    return OrderStatus(entry_order.client_order_id, ",".join(s.broker_order_id or "" for s in statuses), status, filled, px)


def apply_fill(db: Session, order: Order, st: OrderStatus) -> None:
    """Idempotently apply broker order state to our books (entry orders open/extend positions)."""
    new_fill = st.filled_qty - order.filled_qty
    # Incremental notional of the new fill (broker reports cumulative qty and average price).
    new_notional = st.filled_qty * (st.avg_fill_price or 0.0) - order.filled_qty * (order.avg_fill_price or 0.0)
    new_fees = st.fees - (order.fees or 0.0)
    order.filled_qty = st.filled_qty
    order.broker_order_id = st.broker_order_id or order.broker_order_id
    order.status = st.status
    order.avg_fill_price = st.avg_fill_price
    order.fees = st.fees
    p = db.get(TradeProposal, order.proposal_id) if order.proposal_id else None
    if new_fill > 1e-12 and order.role == "entry":
        fill_px = st.avg_fill_price or 0.0
        pos = db.get(Position, order.position_id) if order.position_id else None
        side = "long" if order.side == "buy" else "short"
        if pos is None:
            pos = Position(user_id=order.user_id, proposal_id=order.proposal_id, mode=order.mode, symbol=order.symbol,
                           asset_class=CATALOG[order.symbol].asset_class, side=side, quantity=0.0, initial_quantity=0.0,
                           avg_entry=fill_px, stop_loss=p.stop_loss if p else None,
                           take_profits=list(p.take_profits) if p else [], tp_allocation=list(p.tp_allocation) if p else [],
                           tp_filled=[False] * (len(p.take_profits) if p else 0),
                           strategy=",".join(p.analysis.get("strategies", [])) if p else None)
            db.add(pos)
            db.flush()
            order.position_id = pos.id
        pos.quantity += new_fill
        pos.initial_quantity = pos.quantity
        pos.avg_entry = fill_px
        if pos.stop_loss:
            pos.risk_amount = abs(pos.avg_entry - pos.stop_loss) * pos.initial_quantity
        if order.mode == "paper":
            acct = db.get(PaperAccount, order.user_id)
            acct.cash += (-1 if order.side == "buy" else 1) * new_notional - new_fees
            pos.fees += new_fees
    if p is not None and order.role == "entry":
        p.status = {"filled": "filled", "partially_filled": "partially_filled", "submitted": "submitted",
                    "canceled": "canceled", "rejected": "failed"}.get(st.status, p.status)
    db.commit()
    if new_fill > 1e-12:
        audit.record(db, "order.fill", actor="execution", user_id=order.user_id, entity=order.id,
                     payload={"status": st.status, "filled_qty": st.filled_qty, "new_fill": new_fill, "price": st.avg_fill_price})
        notify(db, order.user_id, "order_executed",
               f"{'[PAPER] ' if order.mode == 'paper' else ''}{order.side.upper()} {order.symbol} {st.status.replace('_', ' ')}",
               f"Filled {st.filled_qty:g}/{order.quantity:g} @ {st.avg_fill_price:.5g}. Protective stop and approved targets are active.",
               link_path="/?tab=positions")
        events.publish(order.user_id, "positions", {})


def _reprice(db: Session, p: TradeProposal, quote, acct, cfg, inst, reason: str) -> TradeProposal | None:
    """Rebuild terms at the current price, preserving stop *distance*; needs new approval."""
    d = 1 if p.side == "buy" else -1
    entry = quote.ask if d > 0 else quote.bid
    dist = abs(p.entry_price - p.stop_loss)
    stop = entry - d * dist
    r_mults = [abs(tp - p.entry_price) / dist for tp in p.take_profits]
    tps = [entry + d * m * dist for m in r_mults]
    qty, sizing = size_position(entry, stop, acct, cfg, inst)
    if qty <= 0:
        _fail(db, p, "blocked", reason + " (and no compliant size exists)")
        return None
    plan = dict(p.analysis)
    plan.update(entry=entry, stop_loss=stop, take_profits=tps, quantity=qty, sizing=sizing, current_price=quote.last,
                est_loss=round(qty * dist + p.est_costs, 2), repriced_from=p.id, reprice_reason=reason)
    plan["costs"] = {**plan["costs"], "total_est": p.est_costs}
    p.status = "approved"  # allow supersede transition from approved
    db.commit()
    return supersede(db, p, plan, actor="execution", reason=f"Material change before execution: {reason}")


# ------------------------------------------------------------------ position management (paper)


def close_position(db: Session, pos: Position, qty: float, price: float, kind: str) -> float:
    inst = CATALOG[pos.symbol]
    qty = min(qty, pos.quantity)
    d = 1 if pos.side == "long" else -1
    fees = qty * price * inst.fee_bps / 10_000
    pnl = (price - pos.avg_entry) * d * qty - fees
    order = Order(user_id=pos.user_id, position_id=pos.id, proposal_id=pos.proposal_id,
                  client_order_id=f"goat-{pos.id[:20]}-{kind}-{int(datetime.now().timestamp() * 1000) % 10**9}",
                  broker="paper" if pos.mode == "paper" else "live", mode=pos.mode, role=kind if kind in ("stop", "tp1", "tp2", "tp3") else "close",
                  symbol=pos.symbol, side="sell" if d > 0 else "buy", order_type="market", quantity=qty, filled_qty=qty,
                  avg_fill_price=price, fees=fees, status="filled")
    db.add(order)
    if pos.mode == "paper":
        acct = db.get(PaperAccount, pos.user_id)
        acct.cash += d * qty * price - fees
    pos.quantity -= qty
    pos.realized_pnl += pnl
    pos.fees += fees
    db.add(PnlEvent(user_id=pos.user_id, mode=pos.mode, position_id=pos.id, symbol=pos.symbol, amount=pnl, kind=kind))
    if pos.quantity <= 1e-9:
        pos.quantity, pos.status, pos.closed_at, pos.exit_reason = 0.0, "closed", datetime.now(timezone.utc), kind
    db.commit()
    audit.record(db, "position.exit", actor="execution", user_id=pos.user_id, entity=pos.id,
                 payload={"kind": kind, "qty": qty, "price": price, "pnl": pnl})
    return pnl


def manage_paper_positions(db: Session) -> None:
    """Execute ONLY the protective stop / take-profit legs that were part of the approved terms."""
    broker = get_paper_broker()
    for st in broker.process():  # partial remainders / resting limits
        o = db.execute(select(Order).where(Order.client_order_id == st.client_order_id)).scalar_one_or_none()
        if o:
            apply_fill(db, o, st)
    provider = get_provider()
    rows = db.execute(select(Position).where(Position.mode == "paper", Position.status == "open")).scalars().all()
    for pos in rows:
        try:
            q = provider.get_quote(pos.symbol)
        except DataUnavailable:
            continue
        if q.age() > settings.max_quote_staleness_s:
            continue
        d = 1 if pos.side == "long" else -1
        exit_px = q.bid if d > 0 else q.ask
        slip = exit_px * 2 / 10_000 * d
        if pos.stop_loss is not None and (exit_px - pos.stop_loss) * d <= 0:
            pnl = close_position(db, pos, pos.quantity, exit_px - slip, "stop")
            notify(db, pos.user_id, "order_executed", f"[PAPER] Stop-loss hit: {pos.symbol}", f"Closed at {exit_px:.5g}. P&L {pnl:+.2f}",
                   link_path="/?tab=history")
            continue
        filled = list(pos.tp_filled or [])
        for k, tp in enumerate(pos.take_profits or []):
            if k < len(filled) and not filled[k] and (exit_px - tp) * d >= 0 and pos.status == "open":
                last = all(filled[:k]) and k == len(pos.take_profits) - 1
                qty = pos.quantity if last else pos.initial_quantity * pos.tp_allocation[k]
                pnl = close_position(db, pos, qty, tp, f"tp{k + 1}")
                filled[k] = True
                pos.tp_filled = list(filled)
                db.commit()
                notify(db, pos.user_id, "profit_target", f"[PAPER] Take-profit {k + 1} hit: {pos.symbol}",
                       f"Closed {qty:g} at {tp:.5g}. P&L {pnl:+.2f}", link_path="/?tab=positions")
        events.publish(pos.user_id, "positions", {})


# ------------------------------------------------------------------ kill switch & reconciliation


def kill_switch(db: Session, user: User, *, flatten: bool, reason: str) -> dict:
    """User-initiated emergency stop. Flattening only happens when the user explicitly asks for it."""
    s = get_settings(db, user.id)
    s.kill_switch, s.kill_switch_reason = True, reason
    db.commit()
    canceled, closed = 0, 0
    for p in db.execute(select(TradeProposal).where(TradeProposal.user_id == user.id,
                                                    TradeProposal.status.in_(("pending_approval", "approved")))).scalars():
        p.status, p.status_reason = "canceled", "Kill switch"
        canceled += 1
    for o in db.execute(select(Order).where(Order.user_id == user.id, Order.status.in_(("submitted", "partially_filled", "new")))).scalars():
        try:
            broker_for(db, user.id, o.mode).cancel(o.client_order_id)
            o.status = "canceled"
        except (BrokerError, BrokerUnavailable) as e:
            o.error = f"cancel failed: {e}"
    db.commit()
    if flatten:
        for pos in db.execute(select(Position).where(Position.user_id == user.id, Position.status == "open")).scalars().all():
            try:
                q = get_provider().get_quote(pos.symbol)
                px = q.bid if pos.side == "long" else q.ask
                if pos.mode == "paper":
                    close_position(db, pos, pos.quantity, px, "kill")
                else:
                    b = broker_for(db, user.id, "live")
                    b.submit(OrderRequest(f"goat-kill-{pos.id[:20]}", pos.symbol, "sell" if pos.side == "long" else "buy",
                                          pos.quantity, "market"))
                    close_position(db, pos, pos.quantity, px, "kill")
                closed += 1
            except Exception as e:  # report, never hide
                log.error("flatten failed for %s: %s", pos.symbol, e)
    audit.record(db, "kill_switch.activated", actor="user", user_id=user.id,
                 payload={"flatten": flatten, "reason": reason, "canceled": canceled, "closed": closed})
    notify(db, user.id, "risk_violation", "EMERGENCY STOP ACTIVATED",
           f"All new trading halted. Pending proposals canceled: {canceled}. Positions closed: {closed}.")
    return {"canceled_proposals": canceled, "closed_positions": closed}


def reconcile(db: Session) -> dict:
    """Resolve UNKNOWN orders by asking the broker; clear the halt only when nothing is unresolved."""
    resolved, still = 0, 0
    for o in db.execute(select(Order).where(Order.status.in_(("unknown", "submitted", "partially_filled")), Order.role == "entry")).scalars().all():
        try:
            broker = broker_for(db, o.user_id, o.mode)
            st = broker.get_order(o.client_order_id)
        except (BrokerError, BrokerUnavailable) as e:
            still += 1
            o.error = f"reconcile: {e}"
            continue
        if st is None:
            if o.status == "unknown":
                o.status = "rejected"
                o.error = "Broker has no record of this order (never placed)"
                p = db.get(TradeProposal, o.proposal_id)
                if p:
                    p.status, p.status_reason = "failed", o.error
                resolved += 1
            continue
        was_unknown = o.status == "unknown"
        apply_fill(db, o, st)
        resolved += was_unknown
    db.commit()
    # Clear halts that were caused by unknown orders once none remain.
    from ..models import UserSettings
    for s in db.execute(select(UserSettings).where(UserSettings.trading_halted.is_(True))).scalars():
        unknown = db.execute(select(Order).where(Order.user_id == s.user_id, Order.status == "unknown")).first()
        if not unknown and (s.halt_reason or "").startswith("Order "):
            s.trading_halted, s.halt_reason = False, None
            audit.record(db, "trading.resumed", actor="execution", user_id=s.user_id, payload={"reason": "reconciled"}, commit=False)
    db.commit()
    return {"resolved": resolved, "unresolved": still}
