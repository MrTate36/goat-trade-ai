"""Scanner integration on simulated data: must never crash, never force trades, respect risk."""
from app.models import TradeProposal
from app.signals.scanner import _pick_direction, scan_user


def test_scan_runs_and_only_proposes_risk_approved_setups(client, db, user, provider):
    results = scan_user(db, user)
    assert results, "scanner should report an observation per market/timeframe"
    statuses = {r["status"] for r in results}
    assert statuses <= {"no_setup", "blocked", "proposed", "duplicate", "stale_data", "insufficient_data",
                        "data_unavailable", "account_gate"}
    for p in db.query(TradeProposal).all():
        a = p.analysis
        assert a["risk"]["allowed"] is True
        assert a["quality_score"] >= 60 and len(a["take_profits"]) == 3
        assert a["risk_reward"][0] >= 2.0
        assert "NOT a probability" in a["quality_score_note"]
        assert any("SIMULATED" in f for f in a["failure_reasons"])


def test_requires_independent_confirmations():
    v = lambda n, fam, d=1, q=True: {"name": n, "title": n, "family": fam, "direction": d, "qualified": q}
    assert _pick_direction([v("a", "momentum"), v("b", "momentum"), v("c", "momentum")])[0] == 0  # one family
    assert _pick_direction([v("a", "structure"), v("b", "momentum")])[0] == 0  # too few
    assert _pick_direction([v("a", "structure"), v("b", "momentum"), v("c", "trend")])[0] == 1
    assert _pick_direction([v("a", "structure"), v("b", "momentum"), v("c", "trend"), v("d", "volume", -1)])[0] == 0  # conflict
    assert _pick_direction([v("a", "structure", q=False), v("b", "momentum", q=False), v("c", "trend", q=False)])[0] == 0
