"""Alpaca paper-account integration, exercised against the in-memory FakeAlpaca server."""
import math

import pytest

from app.approvals.service import create_proposal
from app.brokers import live as live_mod
from app.marketdata import real as real_mod
from app.marketdata.base import CATALOG
from app.models import Order, PnlEvent, Position
from app.risk.engine import RiskConfig, size_position, split_qty
from app.services.account import snapshot, venue_instrument

from .fake_alpaca import FakeAlpaca


@pytest.fixture()
def fake(client, db):
    f = FakeAlpaca()
    live_mod.ALPACA_TRANSPORT = f.transport()
    real_mod.ALPACA_DATA_TRANSPORT = f.transport()
    r = client.post("/api/brokers", json={"broker": "alpaca", "environment": "paper", "key_id": "PKTEST1234", "secret": "secret-xyz"})
    assert r.status_code == 200, r.text
    assert client.put("/api/settings", json={"data_source": "alpaca"}).status_code == 200
    assert client.put("/api/settings", json={"paper_broker": "alpaca"}).status_code == 200
    yield f
    live_mod.ALPACA_TRANSPORT = None
    real_mod.ALPACA_DATA_TRANSPORT = None


def propose(db, user, symbol, stop_pct=0.01):
    q = real_mod.get_provider().get_quote(symbol)
    entry, stop = q.ask, round(q.ask * (1 - stop_pct), 2)
    r = entry - stop
    tps = [math.ceil((entry + m * r) * 100) / 100 for m in (2, 3, 4)]  # round targets outward, like the planner
    inst = venue_instrument(db, user.id, "paper", CATALOG[symbol])
    qty, _ = size_position(entry, stop, snapshot(db, user.id, "paper"), RiskConfig(), inst)
    slices = split_qty(qty, [0.5, 0.3, 0.2], inst.lot_step)
    plan = {"symbol": symbol, "asset_class": inst.asset_class, "timeframe": "1h", "side": "buy", "order_type": "market",
            "quantity": qty, "entry": entry, "stop_loss": stop, "take_profits": tps,
            "tp_allocation": [s / qty for s in slices], "costs": {"total_est": 1.0}, "quality_score": 80, "strategies": ["x"]}
    return create_proposal(db, user_id=user.id, mode="paper", plan=plan, dedupe_key=f"{symbol}-{qty}")


def approve(client, p):
    return client.post(f"/api/proposals/{p.id}/approve", json={"terms_hash": p.terms_hash, "confirm": True})


def fresh_quotes():
    for sub in real_mod.get_provider().providers:
        sub._quotes.clear()


def test_connecting_switches_to_real_feed(client, fake):
    s = client.get("/api/settings").json()
    assert s["data_source"] == "alpaca" and s["paper_broker"] == "alpaca" and s["active_feed"] == "ALPACA"
    assert s["active_feed_simulated"] is False
    q = real_mod.get_provider().get_quote("AAPL")
    assert q.simulated is False and q.source == "ALPACA"
    # account balance now comes from the Alpaca paper account
    assert client.get("/api/account").json()["cash"] == pytest.approx(100_000)


def test_connection_test_endpoint_is_read_only(client, fake):
    cid = client.get("/api/brokers").json()["connected"][0]["id"]
    r = client.post(f"/api/brokers/{cid}/test").json()
    assert r["account"]["equity"] == pytest.approx(100_000) and "SPY" in r["quotes"]
    assert fake.posted == []


def test_alpaca_venue_requires_real_data(client, db):
    f = FakeAlpaca()
    live_mod.ALPACA_TRANSPORT = f.transport()
    try:
        client.post("/api/brokers", json={"broker": "alpaca", "environment": "paper", "key_id": "PKTEST1234", "secret": "s3cret"})
        r = client.put("/api/settings", json={"paper_broker": "alpaca"})
        assert r.status_code == 400 and "data source" in r.text
    finally:
        live_mod.ALPACA_TRANSPORT = None


def test_stock_trade_uses_whole_share_brackets_and_syncs_exits(client, db, user, fake):
    p = propose(db, user, "AAPL")
    assert p.quantity == int(p.quantity)
    r = approve(client, p)
    assert r.status_code == 200, r.text
    assert len(fake.posted) == 3
    for k, body in enumerate(fake.posted):
        assert body["order_class"] == "bracket" and float(body["qty"]) == int(float(body["qty"]))
        assert float(body["take_profit"]["limit_price"]) == pytest.approx(p.take_profits[k], abs=0.01)
        assert float(body["stop_loss"]["stop_price"]) == pytest.approx(p.stop_loss, abs=0.01)
    assert sum(float(b["qty"]) for b in fake.posted) == pytest.approx(p.quantity)
    pos = db.query(Position).one()
    assert pos.managed_by == "broker" and pos.broker == "alpaca" and len(pos.leg_client_ids) == 3

    # Alpaca fills take-profit 1 -> next reconciliation books it exactly once
    fake.fill_leg(pos.leg_client_ids[0], "tp")
    client.post("/api/reconcile")
    client.post("/api/reconcile")
    db.expire_all()
    ev = db.query(PnlEvent).all()
    assert [e.kind for e in ev] == ["tp1"]
    q1 = float(fake.posted[0]["qty"])
    assert ev[0].amount == pytest.approx(q1 * (p.take_profits[0] - p.entry_price), rel=0.01)
    pos = db.query(Position).one()
    assert pos.quantity == pytest.approx(p.quantity - q1) and pos.tp_filled[0]

    # the remaining slices are stopped out -> position closed, no duplicate bookings
    fake.fill_leg(pos.leg_client_ids[1], "stop")
    fake.fill_leg(pos.leg_client_ids[2], "stop")
    client.post("/api/reconcile")
    client.post("/api/reconcile")
    db.expire_all()
    pos = db.query(Position).one()
    assert pos.status == "closed" and pos.exit_reason == "stop"
    assert db.query(PnlEvent).count() == 3
    assert len(fake.posted) == 3  # the app never sent extra orders - the broker's legs did the work


def test_crypto_has_no_brackets_engine_sends_one_stop_exit(client, db, user, fake):
    from app.execution.engine import manage_positions

    p = propose(db, user, "BTC/USD")
    assert approve(client, p).status_code == 200
    assert len(fake.posted) == 1 and "order_class" not in fake.posted[0]
    assert fake.posted[0]["time_in_force"] == "gtc"
    pos = db.query(Position).one()
    assert pos.managed_by == "engine"
    fake.prices["BTC/USD"] = p.stop_loss * 0.995
    fresh_quotes()
    manage_positions(db)
    manage_positions(db)
    db.expire_all()
    sells = [b for b in fake.posted if b["side"] == "sell"]
    assert len(sells) == 1 and sells[0]["client_order_id"].endswith("-stop")
    pos = db.query(Position).one()
    assert pos.status == "closed" and pos.exit_reason == "stop"


def test_crypto_take_profit_exit(client, db, user, fake):
    from app.execution.engine import manage_positions

    p = propose(db, user, "ETH/USD")
    r = approve(client, p)
    assert r.status_code == 200, r.text
    fake.prices["ETH/USD"] = p.take_profits[0] * 1.001
    fresh_quotes()
    manage_positions(db)
    db.expire_all()
    pos = db.query(Position).one()
    assert pos.tp_filled[0] and pos.quantity == pytest.approx(p.quantity * (1 - p.tp_allocation[0]), rel=1e-6)
    assert db.query(PnlEvent).one().kind == "tp1"


def test_unfilled_entry_is_picked_up_by_reconciliation(client, db, user, fake):
    fake.fill_instantly = False
    p = propose(db, user, "AAPL")
    r = approve(client, p)
    assert r.json()["execution"]["status"] == "submitted"
    assert db.query(Position).count() == 0
    fake.fill_pending_entries()
    client.post("/api/reconcile")
    db.expire_all()
    pos = db.query(Position).one()
    assert pos.quantity == pytest.approx(p.quantity) and pos.managed_by == "broker"


def test_broker_outage_blocks_before_any_order(client, db, user, fake):
    p = propose(db, user, "AAPL")
    fake.down = True
    r = approve(client, p)
    assert r.status_code == 409
    assert fake.posted == [] and db.query(Order).count() == 0


def test_fractional_stock_quantity_rejected_on_modify(client, db, user, fake):
    p = propose(db, user, "AAPL")
    r = client.post(f"/api/proposals/{p.id}/modify", json={"quantity": 3.5})
    assert r.status_code == 422 and "whole" in r.text


def test_kill_switch_flattens_alpaca_bracket_position(client, db, user, fake):
    p = propose(db, user, "AAPL")
    approve(client, p)
    r = client.post("/api/kill-switch", json={"flatten": True, "reason": "test"}).json()
    assert r["closed_positions"] == 1 and not r["failed"]
    legs = [o for o in fake.orders.values() if o.get("_kind")]
    assert legs and all(o["status"] == "canceled" for o in legs)
    assert fake.posted[-1]["side"] == "sell" and fake.posted[-1]["client_order_id"].startswith("goat-kill-")
    db.expire_all()
    assert db.query(Position).one().status == "closed"


def test_removing_alpaca_reverts_to_simulator(client, db, fake):
    cid = client.get("/api/brokers").json()["connected"][0]["id"]
    assert client.delete(f"/api/brokers/{cid}").status_code == 200
    s = client.get("/api/settings").json()
    assert s["data_source"] == "simulated" and s["paper_broker"] == "internal" and s["active_feed_simulated"] is True


def test_price_ticker_never_polls_the_broker(client, fake):
    """Real feeds broadcast cached stream quotes only - no REST call per symbol per second."""
    from app.main import _tick

    calls = []
    orig = fake.handler
    fake_transport_handler = lambda req: (calls.append(req.url.path), orig(req))[1]
    real_mod.get_provider().providers[0]._client._transport = __import__("httpx").MockTransport(fake_transport_handler)
    for _ in range(5):
        _tick()
    assert calls == []
