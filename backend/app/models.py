"""Database schema (SQLAlchemy 2.0). Works on SQLite (dev/tests) and PostgreSQL."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex


def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite drops tzinfo; normalise everything we read back to aware UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    totp_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UserSettings(Base):
    """Trading mode, kill switch and market permissions. One row per user."""

    __tablename__ = "user_settings"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(8), default="paper")  # paper | live
    live_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    trading_halted: Mapped[bool] = mapped_column(Boolean, default=False)  # unresolved broker error
    halt_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_markets: Mapped[list] = mapped_column(JSON, default=lambda: ["stock", "etf", "crypto", "forex", "commodity"])
    watchlist: Mapped[list] = mapped_column(JSON, default=list)
    timeframes: Mapped[list] = mapped_column(JSON, default=lambda: ["5m", "15m", "1h", "4h", "1d"])
    require_totp_for_paper_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    # simulated | alpaca  (market data source; alpaca uses the stored Alpaca keys)
    data_source: Mapped[str] = mapped_column(String(16), default="simulated")
    # internal (built-in simulator) | alpaca (Alpaca paper-trading account)
    paper_broker: Mapped[str] = mapped_column(String(16), default="internal")
    risk_config: Mapped[dict] = mapped_column(JSON, default=dict)
    risk_config_version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class BrokerCredential(Base):
    __tablename__ = "broker_credentials"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    broker: Mapped[str] = mapped_column(String(32))
    environment: Mapped[str] = mapped_column(String(8), default="paper")  # paper | live
    key_id_enc: Mapped[str] = mapped_column(Text)
    secret_enc: Mapped[str] = mapped_column(Text)
    extra_enc: Mapped[str | None] = mapped_column(Text, nullable=True)  # e.g. OANDA account id
    key_hint: Mapped[str] = mapped_column(String(16))  # last 4 chars for display only
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (UniqueConstraint("user_id", "broker", "environment"),)


class PaperAccount(Base):
    __tablename__ = "paper_accounts"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    starting_cash: Mapped[float] = mapped_column(Float, default=100_000.0)
    cash: Mapped[float] = mapped_column(Float, default=100_000.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TradeProposal(Base):
    """An AI/engine-generated trade idea awaiting a human decision.

    `terms_hash` is a SHA-256 over the exact executable terms. Any change to the
    terms produces a new proposal (new hash) and therefore needs a new approval.
    """

    __tablename__ = "trade_proposals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    parent_id: Mapped[str | None] = mapped_column(String(32), nullable=True)  # previous version
    version: Mapped[int] = mapped_column(Integer, default=1)
    mode: Mapped[str] = mapped_column(String(8))  # paper | live
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    asset_class: Mapped[str] = mapped_column(String(16))
    timeframe: Mapped[str] = mapped_column(String(8))
    side: Mapped[str] = mapped_column(String(4))  # buy | sell
    order_type: Mapped[str] = mapped_column(String(12))  # market | limit
    quantity: Mapped[float] = mapped_column(Float)
    entry_price: Mapped[float] = mapped_column(Float)
    stop_loss: Mapped[float] = mapped_column(Float)
    take_profits: Mapped[list] = mapped_column(JSON)  # [tp1, tp2, tp3]
    tp_allocation: Mapped[list] = mapped_column(JSON)  # fraction of qty per TP, sums to 1
    est_costs: Mapped[float] = mapped_column(Float)
    analysis: Mapped[dict] = mapped_column(JSON)  # full deterministic analysis payload
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)  # LLM narrative (optional)
    quality_score: Mapped[int] = mapped_column(Integer)
    terms_hash: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(24), default="pending_approval", index=True)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    dedupe_key: Mapped[str] = mapped_column(String(128), index=True)

    __table_args__ = (Index("ix_prop_user_status", "user_id", "status"),)


class ApprovalGrant(Base):
    """Single-use, short-lived proof that the authenticated user approved exact terms."""

    __tablename__ = "approval_grants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    proposal_id: Mapped[str] = mapped_column(ForeignKey("trade_proposals.id"), unique=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    terms_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    totp_verified: Mapped[bool] = mapped_column(Boolean, default=False)


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    proposal_id: Mapped[str | None] = mapped_column(ForeignKey("trade_proposals.id"), nullable=True, index=True)
    position_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    client_order_id: Mapped[str] = mapped_column(String(64), unique=True)  # idempotency key
    broker: Mapped[str] = mapped_column(String(32))
    broker_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mode: Mapped[str] = mapped_column(String(8))
    role: Mapped[str] = mapped_column(String(12))  # entry | stop | tp1 | tp2 | tp3 | close
    symbol: Mapped[str] = mapped_column(String(32))
    side: Mapped[str] = mapped_column(String(4))
    order_type: Mapped[str] = mapped_column(String(12))  # market | limit | stop
    quantity: Mapped[float] = mapped_column(Float)
    limit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    filled_qty: Mapped[float] = mapped_column(Float, default=0.0)
    avg_fill_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    fees: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(20), default="new")
    # new | submitted | partially_filled | filled | canceled | rejected | error | unknown
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Broker-side bracket orders placed for this entry (one per take-profit slice), written BEFORE submission.
    child_client_ids: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Position(Base):
    __tablename__ = "positions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    proposal_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    mode: Mapped[str] = mapped_column(String(8))
    symbol: Mapped[str] = mapped_column(String(32))
    asset_class: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(5))  # long | short
    quantity: Mapped[float] = mapped_column(Float)  # current open qty
    initial_quantity: Mapped[float] = mapped_column(Float)
    avg_entry: Mapped[float] = mapped_column(Float)
    stop_loss: Mapped[float | None] = mapped_column(Float, nullable=True)
    take_profits: Mapped[list] = mapped_column(JSON, default=list)
    tp_allocation: Mapped[list] = mapped_column(JSON, default=list)
    tp_filled: Mapped[list] = mapped_column(JSON, default=list)  # bools
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    fees: Mapped[float] = mapped_column(Float, default=0.0)
    risk_amount: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(10), default="open")  # open | closed
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    strategy: Mapped[str | None] = mapped_column(String(64), nullable=True)
    broker: Mapped[str] = mapped_column(String(32), default="paper")
    # engine = this app watches stop/targets and sends closing orders; broker = broker-side bracket orders
    managed_by: Mapped[str] = mapped_column(String(8), default="engine")
    leg_client_ids: Mapped[list] = mapped_column(JSON, default=list)  # broker bracket parents (one per TP slice)
    booked_legs: Mapped[list] = mapped_column(JSON, default=list)  # broker leg ids already booked as P&L


class AuditLog(Base):
    """Append-only, hash-chained audit trail. Tampering breaks the chain."""

    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    user_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    actor: Mapped[str] = mapped_column(String(32))  # user | system | scanner | execution | risk
    action: Mapped[str] = mapped_column(String(64), index=True)
    entity: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    link: Mapped[str | None] = mapped_column(String(255), nullable=True)
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class NotificationChannel(Base):
    __tablename__ = "notification_channels"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    channel: Mapped[str] = mapped_column(String(16))  # telegram | discord | email | sms | push
    config_enc: Mapped[str] = mapped_column(Text)  # encrypted JSON
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    __table_args__ = (UniqueConstraint("user_id", "channel"),)


class EconomicEvent(Base):
    __tablename__ = "economic_events"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    title: Mapped[str] = mapped_column(String(255))
    country: Mapped[str] = mapped_column(String(8))  # e.g. US, EU
    impact: Mapped[str] = mapped_column(String(8))  # low | medium | high
    category: Mapped[str] = mapped_column(String(32), default="other")  # fomc, cpi, nfp, earnings, crypto ...
    symbols: Mapped[list] = mapped_column(JSON, default=list)  # specific symbols (earnings)
    source: Mapped[str] = mapped_column(String(64))  # "manual" or provider name
    created_by: Mapped[str | None] = mapped_column(String(32), nullable=True)


class StrategyConfig(Base):
    __tablename__ = "strategy_configs"
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class StrategyChangeProposal(Base):
    __tablename__ = "strategy_change_proposals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    strategy: Mapped[str] = mapped_column(String(64))
    current_params: Mapped[dict] = mapped_column(JSON)
    proposed_params: Mapped[dict] = mapped_column(JSON)
    evidence: Mapped[dict] = mapped_column(JSON)  # walk-forward OOS comparison
    rationale: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | approved | rejected
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(32), nullable=True)


class BacktestRun(Base):
    __tablename__ = "backtest_runs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    timeframe: Mapped[str] = mapped_column(String(8))
    strategy: Mapped[str] = mapped_column(String(64), index=True)
    params: Mapped[dict] = mapped_column(JSON)
    data_source: Mapped[str] = mapped_column(String(32))
    metrics: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PnlEvent(Base):
    """Realized P&L ledger (one row per closing fill). Drives daily/weekly loss limits."""

    __tablename__ = "pnl_events"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    mode: Mapped[str] = mapped_column(String(8))
    position_id: Mapped[str] = mapped_column(String(32), index=True)
    symbol: Mapped[str] = mapped_column(String(32))
    amount: Mapped[float] = mapped_column(Float)  # net of fees
    kind: Mapped[str] = mapped_column(String(16))  # stop | tp1 | tp2 | tp3 | close | kill
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class EquityMark(Base):
    """First observed equity of each day/week - the baseline for loss limits."""

    __tablename__ = "equity_marks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    mode: Mapped[str] = mapped_column(String(8))
    period_key: Mapped[str] = mapped_column(String(16))  # D:2026-12-02 | W:2026-49
    equity: Mapped[float] = mapped_column(Float)
    __table_args__ = (UniqueConstraint("user_id", "mode", "period_key"),)
