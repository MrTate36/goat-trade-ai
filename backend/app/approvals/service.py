"""Mandatory human-approval workflow.

Invariants enforced here and re-checked by the execution engine:
1. A proposal can only be executed after the authenticated owner approves the
   exact `terms_hash` that was displayed to them.
2. Approval is a compare-and-set (pending -> approved); a second approve of the
   same proposal fails, so double-clicks/replays cannot create two orders.
3. Approval yields a single-use, short-lived grant token (only its hash is stored).
4. Pending proposals expire. Silence never becomes consent.
5. Any change to executable terms (MODIFY or market drift) creates a NEW
   proposal version that needs its own approval.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import audit
from ..config import settings
from ..models import ApprovalGrant, TradeProposal, User, as_utc
from ..security.core import decrypt, random_token, sha256_hex, verify_totp

TERMS_FIELDS = ("id", "user_id", "version", "mode", "symbol", "side", "order_type", "quantity", "entry_price",
                "stop_loss", "take_profits", "tp_allocation")


class ApprovalError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def terms_of(p: TradeProposal) -> dict:
    return {k: getattr(p, k) for k in TERMS_FIELDS}


def compute_terms_hash(p: TradeProposal) -> str:
    canon = json.dumps(terms_of(p), sort_keys=True, separators=(",", ":"), default=lambda x: repr(x))
    return hashlib.sha256(canon.encode()).hexdigest()


def create_proposal(db: Session, *, user_id: str, mode: str, plan: dict, dedupe_key: str, ttl_s: int | None = None,
                    parent: TradeProposal | None = None) -> TradeProposal | None:
    """Persist a proposal unless an equivalent one is already pending (dedupe)."""
    from ..backtest.engine import json_safe

    plan = json_safe(plan)
    now = datetime.now(timezone.utc)
    if parent is None:
        dup = db.execute(select(TradeProposal).where(
            TradeProposal.user_id == user_id, TradeProposal.dedupe_key == dedupe_key,
            TradeProposal.status.in_(("pending_approval", "approved", "executing")))).scalars().first()
        if dup and as_utc(dup.expires_at) > now:
            return None
    p = TradeProposal(
        user_id=user_id, mode=mode, symbol=plan["symbol"], asset_class=plan["asset_class"], timeframe=plan["timeframe"],
        side=plan["side"], order_type=plan["order_type"], quantity=float(plan["quantity"]), entry_price=float(plan["entry"]),
        stop_loss=float(plan["stop_loss"]), take_profits=[float(x) for x in plan["take_profits"]],
        tp_allocation=list(plan["tp_allocation"]), est_costs=float(plan["costs"]["total_est"]), analysis=plan,
        quality_score=int(plan["quality_score"]), status="pending_approval", dedupe_key=dedupe_key,
        expires_at=now + timedelta(seconds=ttl_s or settings.approval_ttl_s), terms_hash="",
        parent_id=parent.id if parent else None, version=(parent.version + 1) if parent else 1,
    )
    db.add(p)
    db.flush()  # assigns id
    p.terms_hash = compute_terms_hash(p)
    audit.record(db, "proposal.created", actor="scanner" if parent is None else "user", user_id=user_id, entity=p.id,
                 payload={"terms": terms_of(p), "terms_hash": p.terms_hash, "score": p.quality_score}, commit=False)
    db.commit()
    return p


def expire_stale(db: Session) -> list[TradeProposal]:
    now = datetime.now(timezone.utc)
    rows = db.execute(select(TradeProposal).where(TradeProposal.status == "pending_approval")).scalars().all()
    out = []
    for p in rows:
        if as_utc(p.expires_at) <= now:
            res = db.execute(update(TradeProposal).where(TradeProposal.id == p.id, TradeProposal.status == "pending_approval")
                             .values(status="expired", status_reason="Approval window elapsed - no action taken", decided_at=now))
            if res.rowcount:
                audit.record(db, "proposal.expired", user_id=p.user_id, entity=p.id, commit=False)
                out.append(p)
    db.commit()
    return out


def _load_owned(db: Session, user: User, proposal_id: str) -> TradeProposal:
    p = db.get(TradeProposal, proposal_id)
    if not p or p.user_id != user.id:
        raise ApprovalError("NOT_FOUND", "Proposal not found", 404)
    return p


def _check_pending(db: Session, p: TradeProposal) -> None:
    if p.status != "pending_approval":
        raise ApprovalError("NOT_PENDING", f"Proposal is {p.status}; it can no longer be decided")
    if as_utc(p.expires_at) <= datetime.now(timezone.utc):
        expire_stale(db)
        raise ApprovalError("EXPIRED", "Approval window has expired - wait for a fresh proposal", 410)
    if compute_terms_hash(p) != p.terms_hash:
        raise ApprovalError("TAMPERED", "Stored terms do not match their hash - refusing", 500)


@dataclass
class Grant:
    token: str
    proposal_id: str
    expires_at: datetime


def approve(db: Session, user: User, proposal_id: str, *, terms_hash: str, totp_code: str | None,
            client_ip: str | None, require_totp: bool) -> Grant:
    p = _load_owned(db, user, proposal_id)
    _check_pending(db, p)
    if terms_hash != p.terms_hash:
        raise ApprovalError("TERMS_MISMATCH", "The terms you approved differ from the current terms - review again")
    totp_ok = False
    if require_totp:
        if not (user.totp_enabled and user.totp_secret_enc):
            raise ApprovalError("TOTP_REQUIRED", "Two-factor authentication must be enabled", 403)
        if not verify_totp(decrypt(user.totp_secret_enc), totp_code):
            audit.record(db, "proposal.approve_failed_totp", actor="user", user_id=user.id, entity=p.id, payload={"ip": client_ip})
            raise ApprovalError("TOTP_INVALID", "Invalid 2FA code", 403)
        totp_ok = True
    now = datetime.now(timezone.utc)
    res = db.execute(update(TradeProposal)
                     .where(TradeProposal.id == p.id, TradeProposal.status == "pending_approval",
                            TradeProposal.terms_hash == terms_hash)
                     .values(status="approved", decided_at=now))
    if res.rowcount != 1:
        db.rollback()
        raise ApprovalError("ALREADY_DECIDED", "Proposal was already decided (duplicate request blocked)")
    token = random_token()
    exp = now + timedelta(seconds=settings.grant_ttl_s)
    db.add(ApprovalGrant(proposal_id=p.id, user_id=user.id, token_hash=sha256_hex(token), terms_hash=p.terms_hash,
                         expires_at=exp, client_ip=client_ip, totp_verified=totp_ok))
    audit.record(db, "proposal.approved", actor="user", user_id=user.id, entity=p.id,
                 payload={"terms_hash": p.terms_hash, "ip": client_ip, "totp": totp_ok}, commit=False)
    db.commit()
    return Grant(token, p.id, exp)


def reject(db: Session, user: User, proposal_id: str, reason: str | None = None) -> TradeProposal:
    p = _load_owned(db, user, proposal_id)
    if p.status != "pending_approval":
        raise ApprovalError("NOT_PENDING", f"Proposal is {p.status}")
    res = db.execute(update(TradeProposal).where(TradeProposal.id == p.id, TradeProposal.status == "pending_approval")
                     .values(status="rejected", status_reason=reason or "Rejected by user", decided_at=datetime.now(timezone.utc)))
    if res.rowcount != 1:
        db.rollback()
        raise ApprovalError("ALREADY_DECIDED", "Proposal was already decided")
    audit.record(db, "proposal.rejected", actor="user", user_id=user.id, entity=p.id, payload={"reason": reason}, commit=False)
    db.commit()
    db.refresh(p)
    return p


def supersede(db: Session, old: TradeProposal, new_plan: dict, *, actor: str, reason: str) -> TradeProposal:
    """Replace `old` with a new version (fresh approval required)."""
    res = db.execute(update(TradeProposal).where(TradeProposal.id == old.id,
                                                 TradeProposal.status.in_(("pending_approval", "approved")))
                     .values(status="superseded", status_reason=reason, decided_at=datetime.now(timezone.utc)))
    if res.rowcount != 1:
        db.rollback()
        raise ApprovalError("NOT_PENDING", "Proposal can no longer be modified")
    new = create_proposal(db, user_id=old.user_id, mode=old.mode, plan=new_plan, dedupe_key=old.dedupe_key, parent=old)
    audit.record(db, "proposal.superseded", actor=actor, user_id=old.user_id, entity=old.id,
                 payload={"new_id": new.id, "reason": reason})
    return new


def consume_grant(db: Session, token: str, user_id: str) -> tuple[ApprovalGrant, TradeProposal]:
    """Server-side verification of a valid, single-use approval. Used by the execution engine."""
    th = sha256_hex(token)
    g = db.execute(select(ApprovalGrant).where(ApprovalGrant.token_hash == th)).scalar_one_or_none()
    if not g or g.user_id != user_id:
        raise ApprovalError("GRANT_INVALID", "No valid approval for this order", 403)
    now = datetime.now(timezone.utc)
    if g.used_at is not None:
        raise ApprovalError("GRANT_USED", "Approval was already used - duplicate execution blocked")
    if as_utc(g.expires_at) <= now:
        raise ApprovalError("GRANT_EXPIRED", "Approval grant expired before execution", 410)
    res = db.execute(update(ApprovalGrant).where(ApprovalGrant.id == g.id, ApprovalGrant.used_at.is_(None)).values(used_at=now))
    if res.rowcount != 1:
        db.rollback()
        raise ApprovalError("GRANT_USED", "Approval was already used - duplicate execution blocked")
    p = db.get(TradeProposal, g.proposal_id)
    if not p or p.status != "approved" or p.terms_hash != g.terms_hash or compute_terms_hash(p) != g.terms_hash:
        db.rollback()
        raise ApprovalError("GRANT_MISMATCH", "Approved terms no longer match the proposal", 409)
    db.commit()
    return g, p
