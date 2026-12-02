"""Account state: settings, risk config, broker resolution and risk snapshots."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..brokers.base import BrokerError, BrokerUnavailable
from ..brokers.live import BROKERS, build_live_broker
from ..brokers.paper import get_paper_broker
from ..marketdata.base import DataUnavailable
from ..marketdata.real import get_provider
from ..models import (BrokerCredential, EquityMark, PaperAccount, PnlEvent, Position, User, UserSettings, as_utc)
from ..risk.engine import AccountSnapshot, OpenPos, RiskConfig
from ..security.core import decrypt


def get_settings(db: Session, user: User | str) -> UserSettings:
    uid = user if isinstance(user, str) else user.id
    s = db.get(UserSettings, uid)
    if not s:
        s = UserSettings(user_id=uid, risk_config=RiskConfig().model_dump(), watchlist=[
            "AAPL", "NVDA", "MSFT", "SPY", "QQQ", "BTC/USD", "ETH/USD", "EUR/USD", "XAU/USD", "GLD"])
        db.add(s)
        db.commit()
    return s


def get_risk_config(s: UserSettings) -> RiskConfig:
    return RiskConfig(**(s.risk_config or {})).clamped()


def ensure_paper_account(db: Session, user_id: str) -> PaperAccount:
    a = db.get(PaperAccount, user_id)
    if not a:
        a = PaperAccount(user_id=user_id)
        db.add(a)
        db.commit()
    return a


def _cred(db: Session, user_id: str, broker: str | None, environment: str) -> BrokerCredential | None:
    q = select(BrokerCredential).where(BrokerCredential.user_id == user_id, BrokerCredential.environment == environment)
    if broker:
        q = q.where(BrokerCredential.broker == broker)
    return db.execute(q).scalars().first()


def live_broker_for(db: Session, user_id: str):
    cred = _cred(db, user_id, None, "live")
    if not cred:
        return None
    return build_live_broker(cred.broker, decrypt(cred.key_id_enc), decrypt(cred.secret_enc), "live")


def paper_venue(db: Session, user_id: str) -> str:
    """'internal' (built-in simulator) or 'alpaca' (Alpaca paper account, needs stored paper keys)."""
    s = get_settings(db, user_id)
    if s.paper_broker == "alpaca" and _cred(db, user_id, "alpaca", "paper"):
        return "alpaca"
    return "internal"


def broker_for(db: Session, user_id: str, mode: str):
    if mode == "paper":
        if paper_venue(db, user_id) == "alpaca":
            c = _cred(db, user_id, "alpaca", "paper")
            return build_live_broker("alpaca", decrypt(c.key_id_enc), decrypt(c.secret_enc), "paper")
        return get_paper_broker()
    b = live_broker_for(db, user_id)
    if b is None:
        raise BrokerError("No live broker connected")
    return b


def is_internal(broker) -> bool:
    return getattr(broker, "name", "") == "paper"


def broker_markets(db: Session, user_id: str, mode: str) -> set[str]:
    if mode == "paper":
        if paper_venue(db, user_id) == "alpaca":
            return set(BROKERS["alpaca"]["markets"])
        return get_paper_broker().supported_markets
    cred = _cred(db, user_id, None, "live")
    if not cred or not BROKERS.get(cred.broker, {}).get("implemented"):
        return set()
    return set(BROKERS[cred.broker]["markets"])


def venue_instrument(db: Session, user_id: str, mode: str, inst):
    """Instrument adjusted to the venue's quantity rules (e.g. whole shares for Alpaca stock brackets)."""
    from dataclasses import replace

    from ..brokers.live import lot_step_for

    try:
        b = broker_for(db, user_id, mode)
    except BrokerError:
        return inst
    step = lot_step_for(b, inst.asset_class, inst.lot_step)
    if step != inst.lot_step:
        return replace(inst, lot_step=step, fractional=step < 1)
    return inst


def _period_keys(now: datetime) -> tuple[str, str]:
    iso = now.isocalendar()
    return f"D:{now:%Y-%m-%d}", f"W:{iso.year}-{iso.week:02d}"


def _baseline(db: Session, user_id: str, mode: str, key: str, equity: float) -> float:
    row = db.execute(select(EquityMark).where(EquityMark.user_id == user_id, EquityMark.mode == mode,
                                              EquityMark.period_key == key)).scalar_one_or_none()
    if row:
        return row.equity
    try:
        db.add(EquityMark(user_id=user_id, mode=mode, period_key=key, equity=equity))
        db.commit()
    except IntegrityError:
        db.rollback()
        row = db.execute(select(EquityMark).where(EquityMark.user_id == user_id, EquityMark.mode == mode,
                                                  EquityMark.period_key == key)).scalar_one()
        return row.equity
    return equity


def _mark(symbol: str, fallback: float) -> float:
    try:
        return get_provider().get_quote(symbol).mid
    except DataUnavailable:
        return fallback


def open_positions(db: Session, user_id: str, mode: str) -> list[Position]:
    return list(db.execute(select(Position).where(Position.user_id == user_id, Position.mode == mode,
                                                  Position.status == "open")).scalars())


def snapshot(db: Session, user_id: str, mode: str | None = None, now: datetime | None = None) -> AccountSnapshot:
    now = now or datetime.now(timezone.utc)
    s = get_settings(db, user_id)
    mode = mode or s.mode
    rows = open_positions(db, user_id, mode)
    opens = [OpenPos(p.symbol, p.side, p.quantity, p.avg_entry, _mark(p.symbol, p.avg_entry), p.stop_loss) for p in rows]
    halted, halt_reason = s.trading_halted, s.halt_reason
    if mode == "paper" and paper_venue(db, user_id) == "internal":
        acct = ensure_paper_account(db, user_id)
        long_val = sum(p.quantity * p.mark for p in opens if p.side == "long")
        short_val = sum(p.quantity * p.mark for p in opens if p.side == "short")
        equity = acct.cash + long_val - short_val
        cash = acct.cash
        bp = acct.cash
    else:
        try:
            b = broker_for(db, user_id, mode)
            ba = b.account()
            equity, cash, bp = ba.equity, ba.cash, ba.buying_power
        except (BrokerError, BrokerUnavailable) as e:
            equity = cash = bp = 0.0
            halted, halt_reason = True, f"Broker account unavailable: {e}"
    dkey, wkey = _period_keys(now)
    sod = _baseline(db, user_id, mode, dkey, equity)
    sow = _baseline(db, user_id, mode, wkey, equity)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = day_start - timedelta(days=now.weekday())
    realized_today = db.execute(select(func.coalesce(func.sum(PnlEvent.amount), 0.0)).where(
        PnlEvent.user_id == user_id, PnlEvent.mode == mode, PnlEvent.ts >= day_start)).scalar_one()
    realized_week = db.execute(select(func.coalesce(func.sum(PnlEvent.amount), 0.0)).where(
        PnlEvent.user_id == user_id, PnlEvent.mode == mode, PnlEvent.ts >= week_start)).scalar_one()
    closed = db.execute(select(Position).where(Position.user_id == user_id, Position.mode == mode, Position.status == "closed")
                        .order_by(Position.closed_at.desc()).limit(20)).scalars().all()
    streak, last_loss = 0, None
    for p in closed:
        if p.realized_pnl < 0:
            streak += 1
            last_loss = last_loss or as_utc(p.closed_at)
        else:
            break
    return AccountSnapshot(mode=mode, equity=equity, cash=cash, buying_power=bp, start_of_day_equity=sod,
                           start_of_week_equity=sow, realized_today=float(realized_today), realized_week=float(realized_week),
                           positions=opens, consecutive_losses=streak, last_loss_at=last_loss,
                           kill_switch=s.kill_switch, trading_halted=halted, halt_reason=halt_reason)
