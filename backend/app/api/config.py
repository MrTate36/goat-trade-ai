"""Risk settings, market permissions, watchlist, broker credentials, notification channels."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..brokers.base import BrokerError, BrokerUnavailable
from ..brokers.live import BROKERS, build_live_broker
from ..db import get_db
from ..marketdata.base import CATALOG, TIMEFRAMES
from ..marketdata.real import get_provider, refresh_provider
from ..models import BrokerCredential, Notification, NotificationChannel, TradeProposal, User
from ..notifications.dispatcher import CHANNEL_FIELDS, deliver_external
from ..risk.engine import HARD_LIMITS, RiskConfig, validate_config_change
from ..security.core import decrypt, encrypt, verify_totp
from ..security.deps import current_user
from ..services.account import get_risk_config, get_settings, snapshot

router = APIRouter(prefix="/api", tags=["config"])

ALL_MARKETS = ["stock", "etf", "crypto", "forex", "commodity", "futures", "options"]


@router.get("/risk")
def get_risk(user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_settings(db, user.id)
    return {"config": get_risk_config(s).model_dump(), "hard_limits": HARD_LIMITS, "version": s.risk_config_version}


class RiskUpdate(BaseModel):
    config: RiskConfig
    totp_code: str | None = None


@router.put("/risk")
def put_risk(body: RiskUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.totp_enabled and not verify_totp(decrypt(user.totp_secret_enc), body.totp_code):
        raise HTTPException(403, "2FA code required to change risk settings")
    s = get_settings(db, user.id)
    old = get_risk_config(s)
    problems = validate_config_change(old, body.config, snapshot(db, user.id, s.mode))
    if problems:
        raise HTTPException(422, {"code": "RISK_CHANGE_REJECTED", "problems": problems})
    new = body.config.clamped()
    s.risk_config = new.model_dump()
    s.risk_config_version += 1
    db.commit()
    audit.record(db, "risk.config_changed", actor="user", user_id=user.id, payload={"old": old.model_dump(), "new": new.model_dump()})
    return {"config": new.model_dump(), "version": s.risk_config_version}


@router.get("/settings")
def get_user_settings(user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_settings(db, user.id)
    return {"mode": s.mode, "approved_markets": s.approved_markets, "all_markets": ALL_MARKETS, "watchlist": s.watchlist,
            "timeframes": s.timeframes, "all_timeframes": list(TIMEFRAMES), "kill_switch": s.kill_switch,
            "trading_halted": s.trading_halted, "halt_reason": s.halt_reason,
            "require_totp_for_paper_approval": s.require_totp_for_paper_approval, "live_enabled": bool(s.live_enabled_at),
            "data_source": s.data_source, "paper_broker": s.paper_broker, "alpaca_connected": _has_alpaca(db, user.id, None),
            "alpaca_paper_connected": _has_alpaca(db, user.id, "paper"), "active_feed": get_provider().name,
            "active_feed_simulated": getattr(get_provider(), "simulated", False)}


def _has_alpaca(db: Session, user_id: str, env: str | None) -> bool:
    q = select(BrokerCredential).where(BrokerCredential.user_id == user_id, BrokerCredential.broker == "alpaca")
    if env:
        q = q.where(BrokerCredential.environment == env)
    return db.execute(q).first() is not None


def _cancel_pending(db: Session, user_id: str, why: str) -> None:
    for p in db.execute(select(TradeProposal).where(TradeProposal.user_id == user_id,
                                                    TradeProposal.status == "pending_approval")).scalars():
        p.status, p.status_reason = "canceled", why


class SettingsUpdate(BaseModel):
    approved_markets: list[str] | None = None
    watchlist: list[str] | None = Field(None, max_length=60)
    timeframes: list[str] | None = None
    require_totp_for_paper_approval: bool | None = None
    data_source: str | None = Field(None, pattern="^(simulated|alpaca)$")
    paper_broker: str | None = Field(None, pattern="^(internal|alpaca)$")


@router.put("/settings")
def put_user_settings(body: SettingsUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = get_settings(db, user.id)
    if body.approved_markets is not None:
        if any(m not in ALL_MARKETS for m in body.approved_markets):
            raise HTTPException(400, "Unknown market")
        s.approved_markets = body.approved_markets
    if body.watchlist is not None:
        bad = [x for x in body.watchlist if x not in CATALOG]
        if bad:
            raise HTTPException(400, f"Unknown symbols: {bad}")
        s.watchlist = body.watchlist
    if body.timeframes is not None:
        if any(t not in TIMEFRAMES for t in body.timeframes):
            raise HTTPException(400, "Unknown timeframe")
        s.timeframes = body.timeframes
    if body.require_totp_for_paper_approval is not None:
        s.require_totp_for_paper_approval = body.require_totp_for_paper_approval
    venue_changed = False
    if body.data_source is not None and body.data_source != s.data_source:
        if body.data_source == "alpaca" and not _has_alpaca(db, user.id, None):
            raise HTTPException(400, "Connect your Alpaca keys first")
        if body.data_source == "simulated" and (s.paper_broker == "alpaca" or s.mode == "live"):
            raise HTTPException(400, "Real-broker trading needs real data - switch paper execution to the built-in simulator first")
        s.data_source, venue_changed = body.data_source, True
    if body.paper_broker is not None and body.paper_broker != s.paper_broker:
        if body.paper_broker == "alpaca":
            if not _has_alpaca(db, user.id, "paper"):
                raise HTTPException(400, "Connect Alpaca PAPER keys first")
            if (body.data_source or s.data_source) != "alpaca":
                raise HTTPException(400, "Alpaca paper orders fill at real prices - set the data source to Alpaca first")
        s.paper_broker, venue_changed = body.paper_broker, True
    if venue_changed:  # proposals were priced/sized for the previous venue
        _cancel_pending(db, user.id, "Data source or execution venue changed")
    db.commit()
    if body.data_source is not None:
        refresh_provider(db)
    audit.record(db, "settings.changed", actor="user", user_id=user.id, payload=body.model_dump(exclude_none=True))
    return get_user_settings(user, db)


# ------------------------------------------------------------------ brokers


@router.get("/brokers")
def list_brokers(user: User = Depends(current_user), db: Session = Depends(get_db)):
    creds = db.execute(select(BrokerCredential).where(BrokerCredential.user_id == user.id)).scalars().all()
    return {"available": {k: {"markets": sorted(v["markets"]), "implemented": v["implemented"], "fields": v["fields"]}
                          for k, v in BROKERS.items()},
            "connected": [{"id": c.id, "broker": c.broker, "environment": c.environment, "key_hint": f"…{c.key_hint}"} for c in creds]}


class BrokerIn(BaseModel):
    broker: str
    environment: str = Field(pattern="^(paper|live)$")
    key_id: str = Field(min_length=4, max_length=512)
    secret: str = Field(min_length=4, max_length=1024)
    totp_code: str | None = None


@router.post("/brokers")
def connect_broker(body: BrokerIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if body.broker not in BROKERS:
        raise HTTPException(400, "Unknown broker")
    if body.environment == "live" and not (user.totp_enabled and verify_totp(decrypt(user.totp_secret_enc), body.totp_code)):
        raise HTTPException(403, "2FA must be enabled and a valid code supplied to store live credentials")
    if BROKERS[body.broker]["implemented"]:
        try:  # verify the keys work before storing them
            build_live_broker(body.broker, body.key_id, body.secret, body.environment).account()
        except (BrokerError, BrokerUnavailable) as e:
            raise HTTPException(400, f"Could not verify credentials: {e}")
    existing = db.execute(select(BrokerCredential).where(BrokerCredential.user_id == user.id, BrokerCredential.broker == body.broker,
                                                         BrokerCredential.environment == body.environment)).scalar_one_or_none()
    c = existing or BrokerCredential(user_id=user.id, broker=body.broker, environment=body.environment)
    c.key_id_enc, c.secret_enc, c.key_hint = encrypt(body.key_id), encrypt(body.secret), body.key_id[-4:]
    db.add(c)
    db.commit()
    audit.record(db, "broker.connected", actor="user", user_id=user.id, payload={"broker": body.broker, "env": body.environment})
    return {"id": c.id, "broker": c.broker, "environment": c.environment, "key_hint": f"…{c.key_hint}"}


@router.post("/brokers/{cid}/test")
def test_broker(cid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Read-only check: fetch the account and one quote. Never places an order."""
    c = db.get(BrokerCredential, cid)
    if not c or c.user_id != user.id:
        raise HTTPException(404, "Not found")
    if not BROKERS[c.broker]["implemented"]:
        raise HTTPException(400, f"{c.broker} adapter is not implemented yet")
    out: dict = {"broker": c.broker, "environment": c.environment}
    try:
        a = build_live_broker(c.broker, decrypt(c.key_id_enc), decrypt(c.secret_enc), c.environment).account()
        out["account"] = {"equity": a.equity, "cash": a.cash, "buying_power": a.buying_power, "currency": a.currency}
    except (BrokerError, BrokerUnavailable) as e:
        raise HTTPException(502, f"Account check failed: {e}")
    if c.broker == "alpaca":
        from ..marketdata.base import DataUnavailable
        from ..marketdata.real import ALPACA_DATA_TRANSPORT, AlpacaData

        d = AlpacaData(decrypt(c.key_id_enc), decrypt(c.secret_enc), transport=ALPACA_DATA_TRANSPORT)
        for sym in ("SPY", "BTC/USD"):
            try:
                out.setdefault("quotes", {})[sym] = d.get_quote(sym).to_dict()
            except DataUnavailable as e:
                out.setdefault("quotes", {})[sym] = {"error": str(e)}
    audit.record(db, "broker.tested", actor="user", user_id=user.id, payload={"broker": c.broker, "env": c.environment})
    return out


@router.delete("/brokers/{cid}")
def delete_broker(cid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(BrokerCredential, cid)
    if not c or c.user_id != user.id:
        raise HTTPException(404, "Not found")
    db.delete(c)
    s = get_settings(db, user.id)
    if c.environment == "live" and s.mode == "live":
        s.mode = "paper"
    db.commit()
    if c.broker == "alpaca":
        if not _has_alpaca(db, user.id, "paper"):
            s.paper_broker = "internal"
        if not _has_alpaca(db, user.id, None):
            s.data_source = "simulated"
        _cancel_pending(db, user.id, "Broker connection removed")
        db.commit()
        refresh_provider(db)
    audit.record(db, "broker.removed", actor="user", user_id=user.id, payload={"broker": c.broker})
    return {"ok": True}


# ------------------------------------------------------------------ notifications


@router.get("/notifications")
def list_notifications(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.execute(select(Notification).where(Notification.user_id == user.id).order_by(Notification.created_at.desc()).limit(100)).scalars()
    return [{"id": n.id, "kind": n.kind, "title": n.title, "body": n.body, "link": n.link, "read": n.read,
             "created_at": n.created_at.isoformat()} for n in rows]


@router.post("/notifications/read")
def mark_read(user: User = Depends(current_user), db: Session = Depends(get_db)):
    db.query(Notification).filter(Notification.user_id == user.id, Notification.read.is_(False)).update({"read": True})
    db.commit()
    return {"ok": True}


@router.get("/notification-channels")
def list_channels(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.execute(select(NotificationChannel).where(NotificationChannel.user_id == user.id)).scalars().all()
    return {"fields": CHANNEL_FIELDS, "configured": [{"id": c.id, "channel": c.channel, "enabled": c.enabled} for c in rows]}


class ChannelIn(BaseModel):
    channel: str
    config: dict[str, str]
    enabled: bool = True


@router.post("/notification-channels")
def upsert_channel(body: ChannelIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if body.channel not in CHANNEL_FIELDS:
        raise HTTPException(400, "Unknown channel")
    missing = [f for f in CHANNEL_FIELDS[body.channel] if f != "smtp_port" and not body.config.get(f)]
    if missing:
        raise HTTPException(400, f"Missing fields: {missing}")
    c = db.execute(select(NotificationChannel).where(NotificationChannel.user_id == user.id,
                                                     NotificationChannel.channel == body.channel)).scalar_one_or_none()
    c = c or NotificationChannel(user_id=user.id, channel=body.channel)
    c.config_enc, c.enabled = encrypt(body.config), body.enabled
    db.add(c)
    db.commit()
    audit.record(db, "notifications.channel_saved", actor="user", user_id=user.id, payload={"channel": body.channel})
    return {"id": c.id, "channel": c.channel, "enabled": c.enabled}


@router.post("/notification-channels/{channel}/test")
def test_channel(channel: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from ..security.core import decrypt_json

    c = db.execute(select(NotificationChannel).where(NotificationChannel.user_id == user.id,
                                                     NotificationChannel.channel == channel)).scalar_one_or_none()
    if not c:
        raise HTTPException(404, "Channel not configured")
    try:
        deliver_external(channel, decrypt_json(c.config_enc), "Test notification", "GOAT Trade AI channel test.", None)
    except Exception as e:
        raise HTTPException(502, f"Delivery failed: {e}")
    return {"ok": True}
