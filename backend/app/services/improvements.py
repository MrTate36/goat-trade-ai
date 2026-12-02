"""AI-assisted strategy improvement suggestions (require owner approval to deploy)."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..backtest.engine import CostModel
from ..backtest.walkforward import clear_cache, walk_forward
from ..marketdata.base import CATALOG, closed_bars
from ..marketdata.real import get_provider
from ..models import StrategyChangeProposal, StrategyConfig
from ..strategies.library import STRATEGIES


def current_params(db: Session, name: str) -> dict:
    row = db.get(StrategyConfig, name)
    return {**STRATEGIES[name].defaults, **((row.params if row else {}) or {})}


def generate_suggestions(db: Session, symbols: list[str], timeframe: str = "1h", min_gain_r: float = 0.05) -> list[StrategyChangeProposal]:
    from ..ai.llm import strategy_change_rationale

    provider = get_provider()
    frames = {}
    for s in symbols:
        try:
            frames[s] = closed_bars(provider.get_bars(s, timeframe, 1500), timeframe)
        except Exception:
            continue
    created = []
    for name, strat in STRATEGIES.items():
        if not strat.grid:
            continue
        cur = current_params(db, name)
        votes: Counter = Counter()
        cur_exp, new_exp, cur_n = [], [], 0
        per_symbol = {}
        for sym, df in frames.items():
            inst = CATALOG[sym]
            costs = CostModel(fee_bps=inst.fee_bps or 0.5, spread_bps=inst.typical_spread_bps)
            wf = walk_forward(df, strat, costs=costs, timeframe=timeframe, current_params=cur)
            for p in wf.chosen_params:
                votes[tuple(sorted(p.items()))] += 1
            per_symbol[sym] = {"wf_oos": wf.oos, "current_oos": wf.default_oos}
        if not votes:
            continue
        best = dict(votes.most_common(1)[0][0])
        if best == cur:
            continue
        for sym, df in frames.items():
            inst = CATALOG[sym]
            costs = CostModel(fee_bps=inst.fee_bps or 0.5, spread_bps=inst.typical_spread_bps)
            a = walk_forward(df, strat, costs=costs, timeframe=timeframe, current_params=cur).default_oos
            b = walk_forward(df, strat, costs=costs, timeframe=timeframe, current_params=best).default_oos
            cur_exp.append(a["expectancy_r"] * a["trades"])
            new_exp.append(b["expectancy_r"] * b["trades"])
            cur_n += a["trades"]
        if not cur_n or sum(new_exp) - sum(cur_exp) < min_gain_r * max(cur_n, 1):
            continue
        exists = db.execute(select(StrategyChangeProposal).where(StrategyChangeProposal.strategy == name,
                                                                 StrategyChangeProposal.status == "pending")).first()
        if exists:
            continue
        evidence = {"timeframe": timeframe, "symbols": list(frames), "selection_votes": {str(k): v for k, v in votes.items()},
                    "total_oos_R_current": round(sum(cur_exp), 3), "total_oos_R_proposed": round(sum(new_exp), 3),
                    "per_symbol": per_symbol, "data_simulated": getattr(provider, "simulated", False)}
        sp = StrategyChangeProposal(strategy=name, current_params=cur, proposed_params=best, evidence=evidence,
                                    rationale=strategy_change_rationale(name, evidence))
        db.add(sp)
        db.commit()
        audit.record(db, "strategy.suggestion", actor="system", entity=sp.id, payload={"strategy": name, "proposed": best})
        created.append(sp)
    return created


def decide(db: Session, suggestion_id: str, approve: bool, user_id: str) -> StrategyChangeProposal:
    sp = db.get(StrategyChangeProposal, suggestion_id)
    if not sp or sp.status != "pending":
        raise ValueError("Suggestion not pending")
    sp.status = "approved" if approve else "rejected"
    sp.decided_at, sp.decided_by = datetime.now(timezone.utc), user_id
    if approve:
        row = db.get(StrategyConfig, sp.strategy) or StrategyConfig(name=sp.strategy, params={})
        row.params = sp.proposed_params
        row.version = (row.version or 0) + 1
        db.add(row)
        clear_cache()
    db.commit()
    audit.record(db, f"strategy.suggestion_{sp.status}", actor="user", user_id=user_id, entity=sp.id,
                 payload={"strategy": sp.strategy, "params": sp.proposed_params})
    return sp
