"""End-to-end approval & execution safety tests (API level, paper broker, simulated data)."""
import time
from datetime import datetime, timedelta, timezone

import pyotp
import pytest

from app import audit
from app.approvals.service import create_proposal
from app.brokers.paper import get_paper_broker
from app.marketdata.base import CATALOG
from app.models import AuditLog, Order, Position, TradeProposal, UserSettings
from app.risk.engine import RiskConfig, size_position
from app.services.account import snapshot

SYM = "AAPL"


def make_plan(provider, db, user, *, side="buy", stop_pct=0.01, qty=None):
    q = provider.get_quote(SYM)
    entry = q.ask
    d = 1 if side == "buy" else -1
    stop = entry * (1 - d * stop_pct)
    r = abs(entry - stop)
    tps = [entry + d * m * r for m in (2, 3, 4)]
    if qty is None:
        qty, _ = size_position(entry, stop, snapshot(db, user.id, "paper"), RiskConfig(), CATALOG[SYM])
    return {"symbol": SYM, "asset_class": "stock", "timeframe": "1h", "side": side, "order_type": "market",
            "quantity": qty, "entry": entry, "stop_loss": stop, "take_profits": tps, "tp_allocation": [0.5, 0.3, 0.2],
            "costs": {"total_est": 1.0}, "quality_score": 80, "strategies": ["fvg", "macd", "fibonacci"],
            "direction": "bullish" if side == "buy" else "bearish", "strategy_titles": [], "simulated": True}


def propose(provider, db, user, **kw):
    p = create_proposal(db, user_id=user.id, mode="paper", plan=make_plan(provider, db, user, **kw),
                        dedupe_key=f"{SYM}|1h|{kw.get('side', 'buy')}|{time.time()}")
    assert p is not None
    return p


def approve(client, p, **kw):
    body = {"terms_hash": p.terms_hash, "confirm": True, **kw}
    return client.post(f"/api/proposals/{p.id}/approve", json=body)


# ------------------------------------------------------------------ happy path


def test_approve_executes_once_and_opens_protected_position(client, db, user, provider):
    p = propose(provider, db, user)
    r = approve(client, p)
    assert r.status_code == 200, r.text
    assert r.json()["execution"]["status"] == "filled"
    pos = db.query(Position).filter_by(user_id=user.id, status="open").one()
    assert pos.stop_loss == pytest.approx(p.stop_loss) and pos.take_profits == pytest.approx(p.take_profits)
    # duplicate approval / double click
    r2 = approve(client, p)
    assert r2.status_code == 409
    assert db.query(Order).filter_by(proposal_id=p.id).count() == 1


def test_no_execution_without_explicit_confirmation(client, db, user, provider):
    p = propose(provider, db, user)
    r = client.post(f"/api/proposals/{p.id}/approve", json={"terms_hash": p.terms_hash, "confirm": False})
    assert r.status_code == 400
    assert db.query(Order).count() == 0


def test_terms_mismatch_rejected(client, db, user, provider):
    p = propose(provider, db, user)
    r = approve(client, p, terms_hash="0" * 64)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "TERMS_MISMATCH"
    assert db.query(Order).count() == 0


def test_rejected_trade_never_executes(client, db, user, provider):
    p = propose(provider, db, user)
    assert client.post(f"/api/proposals/{p.id}/reject", json={"reason": "no"}).json()["status"] == "rejected"
    assert approve(client, p).status_code == 409
    assert db.query(Order).count() == 0


def test_expired_approval(client, db, user, provider):
    p = propose(provider, db, user)
    p.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    r = approve(client, p)
    assert r.status_code == 410
    db.refresh(p)
    assert p.status == "expired"  # silence is never consent
    assert db.query(Order).count() == 0


def test_grant_is_single_use(client, db, user, provider):
    from app.approvals.service import approve as do_approve
    from app.execution.engine import ExecutionBlocked, execute_with_grant

    p = propose(provider, db, user)
    g = do_approve(db, user, p.id, terms_hash=p.terms_hash, totp_code=None, client_ip=None, require_totp=False)
    execute_with_grant(db, user, g.token)
    with pytest.raises(ExecutionBlocked) as e:
        execute_with_grant(db, user, g.token)
    assert e.value.code == "GRANT_USED"
    assert db.query(Order).count() == 1


def test_forged_grant_rejected(client, db, user):
    from app.execution.engine import ExecutionBlocked, execute_with_grant

    with pytest.raises(ExecutionBlocked) as e:
        execute_with_grant(db, user, "forged-token")
    assert e.value.code == "GRANT_INVALID"


def test_modify_creates_new_version_requiring_approval(client, db, user, provider):
    p = propose(provider, db, user)
    r = client.post(f"/api/proposals/{p.id}/modify", json={"quantity": round(p.quantity / 2, 3)})
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["status"] == "pending_approval" and new["version"] == 2 and new["terms_hash"] != p.terms_hash
    db.refresh(p)
    assert p.status == "superseded"
    assert approve(client, p).status_code == 409  # old version can't be approved
    assert db.query(Order).count() == 0


def test_modify_cannot_bypass_risk(client, db, user, provider):
    p = propose(provider, db, user)
    r = client.post(f"/api/proposals/{p.id}/modify", json={"quantity": p.quantity * 10})
    assert r.status_code == 422


def test_price_drift_requires_reapproval(client, db, user, provider):
    p = propose(provider, db, user)
    provider.set_price(SYM, p.entry_price * 1.01)  # 100bps adverse move > 15bps limit
    r = approve(client, p)
    assert r.status_code == 409
    d = r.json()["detail"]
    assert d["code"] == "REAPPROVAL_REQUIRED" and d["new_proposal_id"]
    new = db.get(TradeProposal, d["new_proposal_id"])
    assert new.status == "pending_approval" and new.entry_price > p.entry_price
    assert db.query(Order).count() == 0


# ------------------------------------------------------------------ data & broker failures


def test_stale_data_blocks(client, db, user, provider):
    p = propose(provider, db, user)
    provider.freeze = True
    provider._last_tick[SYM] -= 120
    r = approve(client, p)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "STALE_DATA"
    assert db.query(Order).count() == 0


def test_feed_outage_blocks(client, db, user, provider):
    p = propose(provider, db, user)
    provider.outage = True
    r = approve(client, p)
    assert r.json()["detail"]["code"] == "DATA_UNAVAILABLE"


def test_broker_rejection(client, db, user, provider):
    p = propose(provider, db, user)
    get_paper_broker().fail_next = "reject"
    r = approve(client, p)
    assert r.json()["detail"]["code"] == "BROKER_REJECTED"
    db.refresh(p)
    assert p.status == "failed" and db.query(Position).count() == 0


def test_network_failure_after_accept_halts_then_reconciles(client, db, user, provider):
    p = propose(provider, db, user)
    get_paper_broker().fail_next = "network_after"
    r = approve(client, p)
    assert r.json()["detail"]["code"] == "BROKER_UNAVAILABLE"
    s = db.get(UserSettings, user.id)
    db.refresh(s)
    assert s.trading_halted
    # While halted, nothing else can execute
    p2 = propose(provider, db, user)
    assert approve(client, p2).json()["detail"]["code"] == "RISK_BLOCKED"
    # Reconciliation finds the order at the broker by client id -> no duplicate, position booked, halt cleared
    assert client.post("/api/reconcile").json()["resolved"] == 1
    db.expire_all()
    assert db.query(Order).filter_by(proposal_id=p.id).one().status == "filled"
    assert db.query(Position).filter_by(status="open").count() == 1
    assert not db.get(UserSettings, user.id).trading_halted


def test_network_failure_before_accept_resolves_as_not_placed(client, db, user, provider):
    p = propose(provider, db, user)
    get_paper_broker().fail_next = "network_before"
    approve(client, p)
    client.post("/api/reconcile")
    db.expire_all()
    o = db.query(Order).filter_by(proposal_id=p.id).one()
    assert o.status == "rejected" and db.query(Position).count() == 0
    assert not db.get(UserSettings, user.id).trading_halted


def test_partial_fill_then_completion(client, db, user, provider):
    from app.execution.engine import manage_paper_positions

    p = propose(provider, db, user)
    get_paper_broker().partial_fill_ratio = 0.4
    r = approve(client, p)
    assert r.json()["execution"]["status"] == "partially_filled"
    pos = db.query(Position).one()
    assert pos.quantity == pytest.approx(p.quantity * 0.4)
    manage_paper_positions(db)
    db.expire_all()
    pos = db.query(Position).one()
    assert pos.quantity == pytest.approx(p.quantity)
    assert db.get(TradeProposal, p.id).status == "filled"


# ------------------------------------------------------------------ protective legs


def test_stop_loss_and_take_profit_execute_automatically(client, db, user, provider):
    from app.execution.engine import manage_paper_positions

    p = propose(provider, db, user)
    approve(client, p)
    provider.set_price(SYM, p.take_profits[0] * 1.0005)
    manage_paper_positions(db)
    db.expire_all()
    pos = db.query(Position).one()
    assert pos.tp_filled[0] and pos.quantity == pytest.approx(p.quantity * 0.5, rel=1e-6)
    provider.set_price(SYM, p.stop_loss * 0.999)
    manage_paper_positions(db)
    db.expire_all()
    pos = db.query(Position).one()
    assert pos.status == "closed" and pos.exit_reason == "stop"


# ------------------------------------------------------------------ kill switch & limits


def test_kill_switch(client, db, user, provider):
    p1 = propose(provider, db, user)
    approve(client, p1)
    p2 = propose(provider, db, user, stop_pct=0.02)
    r = client.post("/api/kill-switch", json={"flatten": True, "reason": "test"})
    assert r.status_code == 200 and r.json()["closed_positions"] == 1
    db.expire_all()
    assert db.get(TradeProposal, p2.id).status == "canceled"
    p3 = propose(provider, db, user)
    assert approve(client, p3).json()["detail"]["code"] == "RISK_BLOCKED"
    assert db.query(Position).filter_by(status="open").count() == 0


def test_daily_loss_limit_blocks_new_trades(client, db, user, provider):
    from app.models import PaperAccount

    snapshot(db, user.id, "paper")  # record start-of-day equity
    db.get(PaperAccount, user.id).cash -= 2500  # -2.5% today
    db.commit()
    p = propose(provider, db, user)
    r = approve(client, p)
    assert r.json()["detail"]["code"] == "RISK_BLOCKED"
    assert "Daily loss limit" in r.json()["detail"]["message"]


# ------------------------------------------------------------------ security


def test_csrf_header_required(client, db, user, provider):
    p = propose(provider, db, user)
    r = client.post(f"/api/proposals/{p.id}/approve", json={"terms_hash": p.terms_hash, "confirm": True},
                    headers={"X-Requested-With": ""})
    assert r.status_code == 403


def test_unauthenticated_cannot_approve(client, db, user, provider):
    p = propose(provider, db, user)
    client.cookies.clear()
    assert approve(client, p).status_code == 401


def test_live_mode_requires_2fa_and_live_approvals_require_totp(client, db, user, provider):
    r = client.post("/api/mode", json={"mode": "live"})
    assert r.status_code == 403
    secret = client.post("/api/auth/2fa/setup").json()["secret"]
    assert client.post("/api/auth/2fa/enable", json={"code": pyotp.TOTP(secret).now()}).status_code == 200
    # a live proposal cannot be approved without a valid TOTP code
    plan = make_plan(provider, db, user)
    p = create_proposal(db, user_id=user.id, mode="live", plan=plan, dedupe_key="live-test")
    r = approve(client, p)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "TOTP_INVALID"
    # Even with a valid code, a live proposal cannot execute while the account is in paper mode.
    r = approve(client, p, totp_code=pyotp.TOTP(secret).now())
    assert r.status_code == 409 and r.json()["detail"]["code"] == "MODE_CHANGED"
    assert db.query(Order).count() == 0


def test_audit_chain_detects_tampering(client, db, user, provider):
    p = propose(provider, db, user)
    approve(client, p)
    ok, _ = audit.verify_chain(db)
    assert ok
    row = db.query(AuditLog).filter_by(action="proposal.approved").one()
    row.payload = {"terms_hash": "forged"}
    db.commit()
    ok, broken = audit.verify_chain(db)
    assert not ok and broken == row.id


def test_registration_closes_after_owner(client):
    r = client.post("/api/auth/register", json={"email": "intruder@example.com", "password": "another-long-password"})
    assert r.status_code == 403


def test_broker_secrets_never_returned(client, db, user):
    from app.models import BrokerCredential
    from app.security.core import encrypt

    db.add(BrokerCredential(user_id=user.id, broker="kraken", environment="paper", key_id_enc=encrypt("KEYID1234"),
                            secret_enc=encrypt("SUPERSECRET"), key_hint="1234"))
    db.commit()
    body = client.get("/api/brokers").text
    assert "SUPERSECRET" not in body and "KEYID1234" not in body


def test_drill_is_labelled_and_still_needs_approval(client, db, user, provider):
    r = client.post("/api/proposals/drill", json={"symbol": "ETH/USD", "timeframe": "15m"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "pending_approval" and d["analysis"]["drill"] is True
    assert d["analysis"]["failure_reasons"][0].startswith("DRILL")
    assert db.query(Order).count() == 0
    assert client.post(f"/api/proposals/{d['id']}/approve", json={"terms_hash": d["terms_hash"], "confirm": True}).status_code == 200
