"""Turns confirmed strategy signals into a complete, deterministic trade plan.

All numbers here (entry, stop, targets, size, P&L estimates, score) come from
deterministic code. The LLM may *explain* a plan afterwards but never produces
or alters any of these values.
"""
from __future__ import annotations

import math
import statistics

import numpy as np
import pandas as pd

from .. import indicators as ind
from ..marketdata.base import TIMEFRAMES, Instrument, Quote
from ..risk.engine import AccountSnapshot, RiskConfig, TradeTerms, estimate_costs, size_position, split_qty

TP_R = (None, 3.0, 4.0)  # TP1 is set from min R:R; TP2/TP3 are fixed R multiples
TP_ALLOCATION = [0.5, 0.3, 0.2]


def _round_px(px: float, tick: float) -> float:
    return round(round(px / tick) * tick, 10)


def _round_out(px: float, tick: float, d: int) -> float:
    n = px / tick
    return round((math.ceil(n - 1e-9) if d > 0 else math.floor(n + 1e-9)) * tick, 10)


def quality_score(*, n_confirm: int, families: int, avg_exp_r: float, htf_align: int, vol_ratio: float,
                  room_ok: bool, spread_ok: bool, vol_shock: bool) -> tuple[int, dict]:
    parts = {
        "confluence": min(15 + 5 * (n_confirm - 3), 25) if n_confirm >= 3 else 5 * n_confirm,
        "family_diversity": min(5 * families, 10),
        "out_of_sample_edge": int(round(np.clip(avg_exp_r / 0.5, 0, 1) * 20)),
        "higher_tf_alignment": {1: 15, 0: 7, -1: 0}[htf_align],
        "volume_confirmation": 10 if vol_ratio >= 1.2 else (5 if vol_ratio >= 1.0 else 0),
        "room_to_target": 10 if room_ok else 0,
        "liquidity_spread": 5 if spread_ok else 0,
        "volatility_normal": 5 if not vol_shock else 0,
    }
    return int(min(sum(parts.values()), 100)), parts


def build_plan(*, symbol: str, inst: Instrument, timeframe: str, df: pd.DataFrame, htf_df: pd.DataFrame | None,
               direction: int, contributors: list[dict], opposing: list[str], quote: Quote, acct: AccountSnapshot,
               cfg: RiskConfig, vol_shock: dict, upcoming_events: list[str]) -> dict:
    d = direction
    side = "buy" if d > 0 else "sell"
    entry = quote.ask if d > 0 else quote.bid
    a = float(ind.atr(df, 14).iloc[-1])
    # Contributor stops were computed from the signal-bar close; re-anchor their distances to the live entry.
    last_close = float(df["close"].iloc[-1])
    dists = [abs(last_close - c["stop"]) for c in contributors if c.get("stop") and not np.isnan(c["stop"])]
    dist = statistics.median(dists) if dists else 1.5 * a
    dist = float(np.clip(dist, 0.5 * a, 4 * a))
    stop = _round_px(entry - d * dist, inst.tick)
    r = abs(entry - stop)
    rr1 = max(cfg.min_risk_reward, 2.0)
    # Round targets *outward* to the tick so rounding can never shave the R:R below the configured minimum.
    tps = [_round_out(entry + d * m * r, inst.tick, d) for m in (rr1, max(TP_R[1], rr1 + 1), max(TP_R[2], rr1 + 2))]

    qty, sizing = size_position(entry, stop, acct, cfg, inst)
    # Per-target quantities in the venue's lot size; the approved allocation is exactly what will be sent.
    slices = split_qty(qty, TP_ALLOCATION, inst.lot_step)
    allocation = [q / qty for q in slices] if qty else list(TP_ALLOCATION)
    terms = TradeTerms(symbol, inst.asset_class, side, qty, entry, stop, tps, "market")
    costs = estimate_costs(terms, inst, quote)
    gross_profit = sum(q * abs(tp - entry) for q, tp in zip(slices, tps))
    gross_loss = qty * r

    # Structure: nearest opposing swing level between entry and TP1 ("room to target").
    sw = ind.confirmed_swings(df, 3, 3)
    levels = (sw["last_sh"] if d > 0 else sw["last_sl"]).dropna().unique()[-10:]
    blocking = [float(lv) for lv in levels if (lv - entry) * d > 0 and (tps[0] - lv) * d > 0]
    room_ok = not blocking

    htf_align = 0
    if htf_df is not None and len(htf_df) > 60:
        e = ind.ema(htf_df["close"], 50)
        slope = e.iloc[-1] - e.iloc[-6]
        htf_align = 1 if slope * d > 0 and (htf_df["close"].iloc[-1] - e.iloc[-1]) * d > 0 else (-1 if slope * d < 0 else 0)
    vr = float(ind.volume_ratio(df).iloc[-1]) if len(df) > 25 else 1.0
    vr = 0.0 if np.isnan(vr) else vr
    families = len({c["family"] for c in contributors})
    avg_exp = float(np.mean([c["oos"]["expectancy_r"] for c in contributors])) if contributors else 0.0
    score, parts = quality_score(n_confirm=len(contributors), families=families, avg_exp_r=avg_exp, htf_align=htf_align,
                                 vol_ratio=vr, room_ok=room_ok, spread_ok=quote.spread_bps <= cfg.max_spread_bps / 2,
                                 vol_shock=vol_shock.get("shock", False))
    regime = str(ind.market_regime(df).iloc[-1])
    bars_held = [c["oos"].get("avg_bars_held", 0) for c in contributors if c["oos"].get("avg_bars_held")]
    est_secs = (statistics.median(bars_held) if bars_held else 20) * TIMEFRAMES[timeframe]

    fail = []
    if blocking:
        fail.append(f"Opposing {'resistance' if d > 0 else 'support'} at {', '.join(f'{x:.5g}' for x in blocking[:3])} sits before TP1")
    if htf_align < 0:
        fail.append("Higher-timeframe trend points the other way")
    if vol_shock.get("shock"):
        fail.append(f"Abnormal volatility (latest range {vol_shock['ratio']}x normal) - stops can be gapped")
    for c in contributors:
        reg = c["oos"].get("by_regime", {}).get(regime)
        if reg and reg["trades"] >= 5 and reg["expectancy_r"] < 0:
            fail.append(f"{c['title']} has had negative out-of-sample expectancy in the current '{regime}' regime")
    if contributors:
        worst_wr = min(c["oos"]["win_rate"] for c in contributors)
        fail.append(f"Even the qualifying strategies lost on {100 - worst_wr * 100:.0f}%+ of out-of-sample trades - losses are normal")
    if opposing:
        fail.append("Unqualified strategies signal the opposite direction: " + ", ".join(opposing))
    if upcoming_events:
        fail.append("Scheduled events within 24h: " + "; ".join(upcoming_events[:3]))
    if vr < 1.0:
        fail.append("Below-average volume on the signal bar")
    if quote.simulated:
        fail.append("SIMULATED DATA - this setup is generated from synthetic prices and is for testing only")
    fail.append("Slippage, gaps and spread widening can make the realised loss larger than the planned stop")

    explanation = [f"{c['title']}: {c['reason']} (OOS: {c['oos']['trades']} trades, PF {c['oos']['profit_factor']}, "
                   f"expectancy {c['oos']['expectancy_r']:+.2f}R)" for c in contributors]
    return {
        "symbol": symbol, "name": inst.name, "asset_class": inst.asset_class, "timeframe": timeframe,
        "side": side, "direction": "bullish" if d > 0 else "bearish", "order_type": "market",
        "current_price": round(quote.last, 10), "bid": quote.bid, "ask": quote.ask,
        "entry": entry, "stop_loss": stop, "take_profits": tps, "tp_allocation": allocation, "tp_quantities": slices,
        "quantity": qty, "sizing": sizing,
        "risk_reward": [round(abs(tp - entry) / r, 2) for tp in tps],
        "est_profit": round(gross_profit - costs["total_est"], 2),
        "est_profit_by_tp": [round(q * abs(tp - entry), 2) for q, tp in zip(slices, tps)],
        "est_loss": round(gross_loss + costs["total_est"], 2),
        "costs": costs,
        "strategies": [c["name"] for c in contributors],
        "strategy_titles": [c["title"] for c in contributors],
        "technical_explanation": explanation,
        "est_duration_seconds": int(est_secs),
        "quality_score": score, "quality_breakdown": parts,
        "quality_score_note": "Heuristic setup-quality score (0-100). It is NOT a probability of winning.",
        "failure_reasons": fail,
        "market_regime": regime, "atr": a, "volume_ratio": round(vr, 2), "htf_alignment": htf_align,
        "data_source": quote.source, "simulated": quote.simulated,
        "evidence": [{"strategy": c["name"], **{k: c["oos"][k] for k in ("trades", "win_rate", "profit_factor", "expectancy_r",
                                                                          "sharpe", "max_drawdown_pct", "net_pnl")}} for c in contributors],
    }
