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
from ..brokers.live import brackets_for, lot_step_for
from ..brokers.paper import get_paper_broker
from ..config import settings
from ..marketdata.base import CATALOG, DataUnavailable
from ..marketdata.real import get_provider
from ..models import Order, PaperAccount, PnlEvent, Position, TradeProposal, User
from ..news.service import blackout_reasons
from ..notifications.dispatcher import notify
from ..risk.engine import TradeTerms, evaluate, size_position, split_qty
from ..services import events
from ..services.account import (broker_for, broker_markets, get_risk_config, get_settings, is_internal, snapshot,
                                venue_instrument)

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
    try:
        broker = broker_for(db, user.id, p.mode)
    except BrokerError as e:
        _fail(db, p, "blocked", str(e))
        raise ExecutionBlocked("NO_BROKER", str(e)) from e
    if quote.simulated and not is_internal(broker):
        _fail(db, p, "blocked", "Orders to a real broker account cannot be based on simulated market data")
        raise ExecutionBlocked("SIMULATED_DATA", "Switch the data source to real market data before trading with a broker account")
    inst = venue_instrument(db, user.id, p.mode, inst)
    step = lot_step_for(broker, p.asset_class, inst.lot_step)
    if step >= 1 and abs(p.quantity - round(p.quantity)) > 1e-9:
        _fail(db, p, "blocked", f"{broker.name} needs whole units for {p.asset_class} bracket orders")
        raise ExecutionBlocked("BAD_QUANTITY", f"{broker.name} requires a whole-number quantity for this order")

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

    # ---- write-ahead the order (and any bracket child ids), then submit
    cid = f"goat-{p.id[:24]}-v{p.version}"
    use_brackets = not is_internal(broker) and brackets_for(broker, p.asset_class)
    slices = split_qty(p.quantity, list(p.tp_allocation), step) if use_brackets else []
    p.status = "executing"
    order = Order(user_id=user.id, proposal_id=p.id, client_order_id=cid, broker=broker.name, mode=p.mode, role="entry",
                  symbol=p.symbol, side=p.side, order_type=p.order_type, quantity=p.quantity,
                  limit_price=p.entry_price if p.order_type == "limit" else None, status="new",
                  child_client_ids=[f"{cid}-{k}" for k, q in enumerate(slices, start=1) if q > 0])
    db.add(order)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ExecutionBlocked("DUPLICATE_ORDER", "An order for this approval already exists")
    audit.record(db, "order.write_ahead", actor="execution", user_id=user.id, entity=order.id,
                 payload={"client_order_id": cid, "proposal": p.id, "terms_hash": p.terms_hash})

    try:
        if use_brackets:
            st = _submit_brackets(broker, p, order, slices)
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


def _aggregate(base_cid: str, total_qty: float, statuses: list[OrderStatus]) -> OrderStatus:
    filled = sum(x.filled_qty for x in statuses)
    px = (sum(x.filled_qty * (x.avg_fill_price or 0) for x in statuses) / filled) if filled else None
    if filled >= total_qty - 1e-9:
        status = "filled"
    elif filled:
        status = "partially_filled"
    elif statuses and all(x.status in ("rejected", "canceled") for x in statuses):
        status = statuses[0].status
    else:
        status = "submitted"
    return OrderStatus(base_cid, ",".join(x.broker_order_id or "" for x in statuses), status, filled, px,
                       sum(x.fees for x in statuses))


def _submit_brackets(broker, p: TradeProposal, entry_order: Order, slices: list[float]) -> OrderStatus:
    """One broker-side bracket per take-profit slice, so the approved stop and every approved target are real orders."""
    statuses = []
    for k, (q, tp) in enumerate(zip(slices, p.take_profits), start=1):
        if q <= 0:
            continue
        statuses.append(broker.submit(OrderRequest(f"{entry_order.client_order_id}-{k}", p.symbol, p.side, q, p.order_type,
                                                   limit_price=entry_order.limit_price, stop_loss=p.stop_loss, take_profit=tp)))
    return _aggregate(entry_order.client_order_id, p.quantity, statuses)


def fetch_entry_status(broker, order: Order) -> OrderStatus | None:
    """Current broker state of an entry order (aggregating bracket children). None = broker has no record."""
    if order.child_client_ids:
        found = [st for st in (broker.get_order(c) for c in order.child_client_ids) if st is not None]
        return _aggregate(order.client_order_id, order.quantity, found) if found else None
    return broker.get_order(order.client_order_id)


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
                           strategy=",".join(p.analysis.get("strategies", [])) if p else None,
                           broker=order.broker, managed_by="broker" if order.child_client_ids else "engine",
                           leg_client_ids=list(order.child_client_ids or []), booked_legs=[])
            db.add(pos)
            db.flush()
            order.position_id = pos.id
        pos.quantity += new_fill
        pos.initial_quantity = pos.quantity
        pos.avg_entry = fill_px
        if pos.stop_loss:
            pos.risk_amount = abs(pos.avg_entry - pos.stop_loss) * pos.initial_quantity
        pos.fees += new_fees
        if order.broker == "paper":  # built-in simulator keeps its own cash ledger
            acct = db.get(PaperAccount, order.user_id)
            acct.cash += (-1 if order.side == "buy" else 1) * new_notional - new_fees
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


# ------------------------------------------------------------------ position management


def close_position(db: Session, pos: Position, qty: float, price: float, kind: str, *, fees: float | None = None,
                   client_order_id: str | None = None, broker_order_id: str | None = None) -> float:
    """Book an exit fill. Cash is only moved for the built-in simulator; real brokers keep their own ledger."""
    inst = CATALOG[pos.symbol]
    qty = min(qty, pos.quantity)
    d = 1 if pos.side == "long" else -1
    fees = qty * price * inst.fee_bps / 10_000 if fees is None else fees
    pnl = (price - pos.avg_entry) * d * qty - fees
    order = Order(user_id=pos.user_id, position_id=pos.id, proposal_id=pos.proposal_id,
                  client_order_id=client_order_id or f"goat-{pos.id[:20]}-{kind}-{int(datetime.now().timestamp() * 1000) % 10**9}",
                  broker=pos.broker, broker_order_id=broker_order_id, mode=pos.mode,
                  role=kind if kind in ("stop", "tp1", "tp2", "tp3") else "close",
                  symbol=pos.symbol, side="sell" if d > 0 else "buy", order_type="market", quantity=qty, filled_qty=qty,
                  avg_fill_price=price, fees=fees, status="filled")
    db.add(order)
    if pos.broker == "paper":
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
                 payload={"kind": kind, "qty": qty, "price": price, "pnl": pnl, "broker": pos.broker})
    return pnl


def _exit_note(db: Session, pos: Position, kind: str, qty: float, price: float, pnl: float) -> None:
    tag = "[PAPER] " if pos.mode == "paper" else ""
    if kind == "stop":
        notify(db, pos.user_id, "order_executed", f"{tag}Stop-loss hit: {pos.symbol}", f"Closed {qty:g} at {price:.5g}. P&L {pnl:+.2f}",
               link_path="/?tab=history")
    else:
        notify(db, pos.user_id, "profit_target", f"{tag}Take-profit {kind[-1]} hit: {pos.symbol}",
               f"Closed {qty:g} at {price:.5g}. P&L {pnl:+.2f}", link_path="/?tab=positions")


def _broker_exit(db: Session, pos: Position, qty: float, kind: str) -> None:
    """Send (or look up) the closing order for an engine-managed position held at a real broker.

    The client order id is deterministic per position+leg, so repeating this on every tick can never
    create a second closing order: the broker returns the existing one.
    """
    broker = broker_for(db, pos.user_id, pos.mode)
    cid = f"goat-x-{pos.id[:20]}-{kind}"
    side = "sell" if pos.side == "long" else "buy"
    st = broker.submit(OrderRequest(cid, pos.symbol, side, qty, "market"))
    pending = [x for x in (pos.booked_legs or []) if x != f"pending:{kind}"]
    if st.status == "filled" and st.filled_qty > 0:
        pos.booked_legs = pending
        pnl = close_position(db, pos, st.filled_qty, st.avg_fill_price or 0.0, kind, fees=st.fees,
                             client_order_id=f"{cid}-book", broker_order_id=st.broker_order_id)
        _exit_note(db, pos, kind, st.filled_qty, st.avg_fill_price or 0.0, pnl)
    elif st.status in ("rejected", "canceled"):
        pos.booked_legs = pending
        db.commit()
        _halt(db, pos.user_id, f"Order {cid} (protective {kind} for {pos.symbol}) was {st.status} by the broker. "
                               "Trading halted - check the position at your broker.")
    else:
        pos.booked_legs = pending + [f"pending:{kind}"]
        db.commit()


def manage_positions(db: Session) -> None:
    """Execute ONLY the protective stop / take-profit legs that were part of the approved terms.

    * Built-in simulator: fills locally.
    * Real broker, engine-managed (e.g. crypto, where brokers lack bracket orders): sends closing orders.
    * Real broker, broker-managed brackets: nothing to do here - see sync_broker_positions.
    """
    broker = get_paper_broker()
    for st in broker.process():  # partial remainders / resting limits on the simulator
        o = db.execute(select(Order).where(Order.client_order_id == st.client_order_id)).scalar_one_or_none()
        if o:
            apply_fill(db, o, st)
    provider = get_provider()
    rows = db.execute(select(Position).where(Position.status == "open", Position.managed_by == "engine")).scalars().all()
    for pos in rows:
        try:
            q = provider.get_quote(pos.symbol)
        except DataUnavailable:
            continue
        if q.age() > settings.max_quote_staleness_s:
            continue
        internal = pos.broker == "paper"
        if not internal and q.simulated:
            continue  # never act on a real account from synthetic prices
        try:
            if not internal and any(str(x).startswith("pending:") for x in (pos.booked_legs or [])):
                for tag in [x for x in pos.booked_legs if str(x).startswith("pending:")]:
                    kind = tag.split(":", 1)[1]
                    _broker_exit(db, pos, pos.quantity if kind == "stop" else
                                 min(pos.quantity, pos.initial_quantity * pos.tp_allocation[int(kind[-1]) - 1]), kind)
                continue
            d = 1 if pos.side == "long" else -1
            exit_px = q.bid if d > 0 else q.ask
            if pos.stop_loss is not None and (exit_px - pos.stop_loss) * d <= 0:
                if internal:
                    px = exit_px - exit_px * 2 / 10_000 * d
                    pnl = close_position(db, pos, pos.quantity, px, "stop")
                    _exit_note(db, pos, "stop", pos.initial_quantity, px, pnl)
                else:
                    _broker_exit(db, pos, pos.quantity, "stop")
                continue
            filled = list(pos.tp_filled or [])
            for k, tp in enumerate(pos.take_profits or []):
                if k < len(filled) and not filled[k] and (exit_px - tp) * d >= 0 and pos.status == "open":
                    last = all(filled[:k]) and k == len(pos.take_profits) - 1
                    qty = pos.quantity if last else min(pos.quantity, pos.initial_quantity * pos.tp_allocation[k])
                    filled[k] = True
                    pos.tp_filled = list(filled)
                    db.commit()
                    if qty <= 1e-12:
                        continue
                    if internal:
                        pnl = close_position(db, pos, qty, tp, f"tp{k + 1}")
                        _exit_note(db, pos, f"tp{k + 1}", qty, tp, pnl)
                    else:
                        _broker_exit(db, pos, qty, f"tp{k + 1}")
                        break  # one broker order per tick
        except (BrokerError, BrokerUnavailable) as e:
            log.warning("exit for %s failed: %s", pos.symbol, e)
        events.publish(pos.user_id, "positions", {})


manage_paper_positions = manage_positions  # backwards-compatible name


def sync_broker_positions(db: Session) -> int:
    """Book stop / take-profit fills of broker-side bracket orders into our positions and P&L ledger."""
    booked = 0
    rows = db.execute(select(Position).where(Position.status == "open", Position.managed_by == "broker")).scalars().all()
    for pos in rows:
        try:
            broker = broker_for(db, pos.user_id, pos.mode)
        except BrokerError:
            continue
        getter = getattr(broker, "get_order_nested", None)
        if getter is None:
            continue
        done = {str(x).split("=")[0]: float(str(x).split("=")[1]) for x in (pos.booked_legs or []) if "=" in str(x)}
        for k, cid in enumerate(pos.leg_client_ids or [], start=1):
            try:
                parent = getter(cid)
            except (BrokerError, BrokerUnavailable) as e:
                log.warning("sync %s: %s", cid, e)
                continue
            if not parent:
                continue
            for leg in parent.get("legs") or []:
                fq = float(leg.get("filled_qty") or 0)
                new = fq - done.get(leg["id"], 0.0)
                if new <= 1e-12 or not leg.get("filled_avg_price"):
                    continue
                kind = "stop" if leg.get("type") in ("stop", "stop_limit", "trailing_stop") else f"tp{int(cid.rsplit('-', 1)[1])}"
                price = float(leg["filled_avg_price"])
                done[leg["id"]] = fq
                pos.booked_legs = [f"{i}={q}" for i, q in done.items()]
                if kind.startswith("tp"):
                    idx = int(kind[2:]) - 1
                    f = list(pos.tp_filled or [])
                    if idx < len(f):
                        f[idx] = True
                        pos.tp_filled = f
                pnl = close_position(db, pos, new, price, kind, fees=0.0, client_order_id=f"goat-sync-{leg['id'][:36]}-{fq:g}",
                                     broker_order_id=leg["id"])
                _exit_note(db, pos, kind, new, price, pnl)
                booked += 1
        events.publish(pos.user_id, "positions", {})
    return booked


# ------------------------------------------------------------------ kill switch & reconciliation


def _cancel_entry(db: Session, o: Order) -> None:
    broker = broker_for(db, o.user_id, o.mode)
    for c in (o.child_client_ids or [o.client_order_id]):
        broker.cancel(c)


def kill_switch(db: Session, user: User, *, flatten: bool, reason: str) -> dict:
    """User-initiated emergency stop. Flattening only happens when the user explicitly asks for it."""
    s = get_settings(db, user.id)
    s.kill_switch, s.kill_switch_reason = True, reason
    db.commit()
    canceled, closed, failed = 0, 0, []
    for p in db.execute(select(TradeProposal).where(TradeProposal.user_id == user.id,
                                                    TradeProposal.status.in_(("pending_approval", "approved")))).scalars():
        p.status, p.status_reason = "canceled", "Kill switch"
        canceled += 1
    for o in db.execute(select(Order).where(Order.user_id == user.id, Order.role == "entry",
                                            Order.status.in_(("submitted", "partially_filled", "new")))).scalars():
        try:
            _cancel_entry(db, o)
            o.status = "canceled"
        except (BrokerError, BrokerUnavailable) as e:
            o.error = f"cancel failed: {e}"
    db.commit()
    if flatten:
        for pos in db.execute(select(Position).where(Position.user_id == user.id, Position.status == "open")).scalars().all():
            try:
                if pos.broker == "paper":
                    q = get_provider().get_quote(pos.symbol)
                    close_position(db, pos, pos.quantity, q.bid if pos.side == "long" else q.ask, "kill")
                else:
                    broker = broker_for(db, user.id, pos.mode)
                    for cid in pos.leg_client_ids or []:  # remove resting bracket legs first
                        nested = getattr(broker, "get_order_nested", lambda c: None)(cid) or {}
                        for leg in nested.get("legs") or []:
                            if leg.get("status") not in ("filled", "canceled", "expired", "rejected"):
                                broker.cancel_by_id(leg["id"]) if hasattr(broker, "cancel_by_id") else None
                    st = broker.submit(OrderRequest(f"goat-kill-{pos.id[:20]}", pos.symbol,
                                                    "sell" if pos.side == "long" else "buy", pos.quantity, "market"))
                    if st.status == "filled":
                        close_position(db, pos, st.filled_qty, st.avg_fill_price or 0.0, "kill", fees=st.fees,
                                       client_order_id=f"goat-kill-{pos.id[:20]}-book")
                    else:
                        failed.append(f"{pos.symbol}: close order {st.status} - check your broker")
                        continue
                closed += 1
            except Exception as e:  # report, never hide
                log.error("flatten failed for %s: %s", pos.symbol, e)
                failed.append(f"{pos.symbol}: {e}")
    audit.record(db, "kill_switch.activated", actor="user", user_id=user.id,
                 payload={"flatten": flatten, "reason": reason, "canceled": canceled, "closed": closed, "failed": failed})
    notify(db, user.id, "risk_violation", "EMERGENCY STOP ACTIVATED",
           f"All new trading halted. Pending proposals canceled: {canceled}. Positions closed: {closed}."
           + (f" NOT closed: {'; '.join(failed)}" if failed else ""))
    return {"canceled_proposals": canceled, "closed_positions": closed, "failed": failed}


def reconcile(db: Session) -> dict:
    """Resolve UNKNOWN / working entry orders by asking the broker, then sync broker-side exits.

    Clears an execution halt only when no unknown orders remain.
    """
    resolved, still = 0, 0
    for o in db.execute(select(Order).where(Order.status.in_(("unknown", "submitted", "partially_filled")), Order.role == "entry")).scalars().all():
        try:
            broker = broker_for(db, o.user_id, o.mode)
            st = fetch_entry_status(broker, o)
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
    synced = sync_broker_positions(db)
    from ..models import UserSettings
    for s in db.execute(select(UserSettings).where(UserSettings.trading_halted.is_(True))).scalars():
        unknown = db.execute(select(Order).where(Order.user_id == s.user_id, Order.status == "unknown")).first()
        if not unknown and (s.halt_reason or "").startswith("Order ") and "after broker error" in (s.halt_reason or ""):
            s.trading_halted, s.halt_reason = False, None
            audit.record(db, "trading.resumed", actor="execution", user_id=s.user_id, payload={"reason": "reconciled"}, commit=False)
    db.commit()
    return {"resolved": resolved, "unresolved": still, "exits_synced": synced}
