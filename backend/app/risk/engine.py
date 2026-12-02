"""Rule-based risk engine - the final authority on whether a trade may exist.

Design rules:
* Pure, deterministic functions. No LLM, no network, no randomness.
* The AI layer cannot call anything that mutates `RiskConfig`; config changes go
  through an authenticated API (2FA when enabled) and are clamped to HARD_LIMITS.
* Position size depends only on equity, the configured risk % and the stop
  distance. Past losses can never increase size (no martingale / recovery sizing).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field

from ..marketdata.base import Instrument, Quote

# Ceilings that no configuration can exceed.
HARD_LIMITS = {
    "max_risk_per_trade_pct": 2.0,
    "max_daily_loss_pct": 10.0,
    "max_weekly_loss_pct": 20.0,
    "max_open_positions": 20,
    "max_position_size_pct": 100.0,
    "max_portfolio_exposure_pct": 100.0,
    "min_risk_reward_floor": 1.0,
    "max_spread_bps": 100.0,
    "max_slippage_bps": 100.0,
}


class RiskConfig(BaseModel):
    """Defaults = conservative paper-trading configuration."""

    max_risk_per_trade_pct: float = Field(0.5, gt=0)
    max_daily_loss_pct: float = Field(2.0, gt=0)
    max_weekly_loss_pct: float = Field(5.0, gt=0)
    max_open_positions: int = Field(3, ge=1)
    max_position_size_pct: float = Field(20.0, gt=0)  # notional as % of equity
    min_risk_reward: float = Field(2.0, ge=1.0)  # measured to TP1
    max_portfolio_exposure_pct: float = Field(50.0, gt=0)
    max_spread_bps: float = Field(10.0, gt=0)
    max_slippage_bps: float = Field(15.0, gt=0)  # allowed drift between approval and execution
    daily_profit_target_pct: float | None = Field(3.0, gt=0)
    max_consecutive_losses: int = Field(3, ge=1)
    loss_cooldown_hours: float = Field(24.0, ge=0)
    min_quality_score: int = Field(60, ge=0, le=100)
    news_blackout_before_min: int = Field(30, ge=0)
    news_blackout_after_min: int = Field(30, ge=0)
    allow_leverage: bool = False
    allow_margin: bool = False
    allow_short: bool = False
    allow_options: bool = False
    allow_futures: bool = False

    def clamped(self) -> "RiskConfig":
        d = self.model_dump()
        for k in ("max_risk_per_trade_pct", "max_daily_loss_pct", "max_weekly_loss_pct", "max_open_positions",
                  "max_position_size_pct", "max_portfolio_exposure_pct", "max_spread_bps", "max_slippage_bps"):
            d[k] = min(d[k], HARD_LIMITS[k])
        d["min_risk_reward"] = max(d["min_risk_reward"], HARD_LIMITS["min_risk_reward_floor"])
        return RiskConfig(**d)


@dataclass
class OpenPos:
    symbol: str
    side: str
    quantity: float
    avg_entry: float
    mark: float
    stop: float | None

    @property
    def notional(self) -> float:
        return abs(self.quantity * self.mark)

    @property
    def open_risk(self) -> float:
        if self.stop is None:
            return self.notional
        d = 1 if self.side == "long" else -1
        return max((self.mark - self.stop) * d * self.quantity, 0.0)

    @property
    def unrealized(self) -> float:
        d = 1 if self.side == "long" else -1
        return (self.mark - self.avg_entry) * d * self.quantity


@dataclass
class AccountSnapshot:
    mode: str
    equity: float
    cash: float
    buying_power: float
    start_of_day_equity: float
    start_of_week_equity: float
    realized_today: float
    realized_week: float
    positions: list[OpenPos] = field(default_factory=list)
    consecutive_losses: int = 0
    last_loss_at: datetime | None = None
    kill_switch: bool = False
    trading_halted: bool = False
    halt_reason: str | None = None

    @property
    def unrealized(self) -> float:
        return sum(p.unrealized for p in self.positions)

    @property
    def exposure(self) -> float:
        return sum(p.notional for p in self.positions)

    @property
    def daily_pnl(self) -> float:
        return self.equity - self.start_of_day_equity

    @property
    def weekly_pnl(self) -> float:
        return self.equity - self.start_of_week_equity

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(unrealized=self.unrealized, exposure=self.exposure, daily_pnl=self.daily_pnl, weekly_pnl=self.weekly_pnl,
                 daily_pnl_pct=self.daily_pnl / self.start_of_day_equity * 100 if self.start_of_day_equity else 0.0)
        return d


@dataclass
class Violation:
    code: str
    message: str
    blocking: bool = True


@dataclass
class RiskDecision:
    allowed: bool
    violations: list[Violation]
    metrics: dict

    def to_dict(self) -> dict:
        return {"allowed": self.allowed, "violations": [asdict(v) for v in self.violations], "metrics": self.metrics}


@dataclass
class TradeTerms:
    symbol: str
    asset_class: str
    side: str  # buy | sell
    quantity: float
    entry: float
    stop: float
    take_profits: list[float]
    order_type: str = "market"

    @property
    def direction(self) -> int:
        return 1 if self.side == "buy" else -1


# ----------------------------------------------------------------- gates


def account_gates(acct: AccountSnapshot, cfg: RiskConfig, now: datetime | None = None) -> list[Violation]:
    """Account-level conditions that stop ALL new recommendations/orders."""
    now = now or datetime.now(timezone.utc)
    v: list[Violation] = []
    if acct.kill_switch:
        v.append(Violation("KILL_SWITCH", "Emergency kill switch is active"))
    if acct.trading_halted:
        v.append(Violation("TRADING_HALTED", f"Trading halted: {acct.halt_reason or 'unresolved broker error'}"))
    sod = acct.start_of_day_equity or acct.equity
    sow = acct.start_of_week_equity or acct.equity
    if acct.daily_pnl <= -cfg.max_daily_loss_pct / 100 * sod:
        v.append(Violation("DAILY_LOSS_LIMIT", f"Daily loss limit of {cfg.max_daily_loss_pct}% reached"))
    if acct.weekly_pnl <= -cfg.max_weekly_loss_pct / 100 * sow:
        v.append(Violation("WEEKLY_LOSS_LIMIT", f"Weekly loss limit of {cfg.max_weekly_loss_pct}% reached"))
    if cfg.daily_profit_target_pct and acct.daily_pnl >= cfg.daily_profit_target_pct / 100 * sod:
        v.append(Violation("DAILY_PROFIT_TARGET", f"Daily profit target of {cfg.daily_profit_target_pct}% reached - done for the day"))
    if acct.consecutive_losses >= cfg.max_consecutive_losses:
        until = (acct.last_loss_at or now) + timedelta(hours=cfg.loss_cooldown_hours)
        if now < until:
            v.append(Violation("CONSECUTIVE_LOSSES", f"{acct.consecutive_losses} consecutive losses - cooling down until {until:%Y-%m-%d %H:%M} UTC"))
    if len(acct.positions) >= cfg.max_open_positions:
        v.append(Violation("MAX_OPEN_POSITIONS", f"Maximum of {cfg.max_open_positions} open positions reached"))
    return v


def market_permitted(asset_class: str, cfg: RiskConfig, approved_markets: list[str], broker_markets: set[str]) -> Violation | None:
    if asset_class not in approved_markets:
        return Violation("MARKET_NOT_APPROVED", f"{asset_class} trading is not enabled by the account owner")
    if broker_markets and asset_class not in broker_markets:
        return Violation("MARKET_NOT_SUPPORTED", f"Connected broker does not support {asset_class}")
    if asset_class == "options" and not cfg.allow_options:
        return Violation("DERIVATIVES_DISABLED", "Options trading is disabled")
    if asset_class == "futures" and not cfg.allow_futures:
        return Violation("DERIVATIVES_DISABLED", "Futures trading is disabled")
    return None


# ----------------------------------------------------------------- sizing


def _round_down(q: float, step: float) -> float:
    return math.floor(q / step + 1e-9) * step if step > 0 else q


def split_qty(qty: float, allocation: list[float], step: float) -> list[float]:
    """Split a quantity across take-profit slices in whole lot steps; the last slice takes the remainder.

    With few units some slices can be zero (e.g. 2 shares over 50/30/20 -> [1, 0, 1]).
    """
    if qty <= 0:
        return [0.0] * len(allocation)
    step = step if step > 0 else 1e-9
    out = [_round_down(qty * f, step) for f in allocation[:-1]]
    out.append(max(qty - sum(out), 0.0))
    return [round(x, 9) for x in out]


def size_position(entry: float, stop: float, acct: AccountSnapshot, cfg: RiskConfig, inst: Instrument) -> tuple[float, dict]:
    """Fixed-fractional sizing. Returns (quantity, breakdown)."""
    risk_unit = abs(entry - stop)
    if risk_unit <= 0 or entry <= 0:
        return 0.0, {"reason": "invalid stop distance"}
    risk_budget = acct.equity * cfg.max_risk_per_trade_pct / 100
    by_risk = risk_budget / risk_unit
    by_size = acct.equity * cfg.max_position_size_pct / 100 / entry
    exposure_room = max(acct.equity * cfg.max_portfolio_exposure_pct / 100 - acct.exposure, 0.0)
    by_exposure = exposure_room / entry
    # No leverage / margin: notional limited to available cash buying power.
    bp = acct.buying_power if (cfg.allow_margin or cfg.allow_leverage) else min(acct.buying_power, acct.cash)
    by_cash = max(bp, 0.0) / (entry * (1 + inst.fee_bps / 10_000))
    raw = min(by_risk, by_size, by_exposure, by_cash)
    step = inst.lot_step if inst.fractional or inst.lot_step != 1 else 1.0
    qty = _round_down(raw, step)
    binding = min((("risk", by_risk), ("position_size", by_size), ("exposure", by_exposure), ("buying_power", by_cash)), key=lambda x: x[1])[0]
    return qty, {"risk_budget": round(risk_budget, 2), "risk_per_unit": risk_unit, "by_risk": by_risk, "by_size": by_size,
                 "by_exposure": by_exposure, "by_cash": by_cash, "binding_constraint": binding}


def estimate_costs(terms: TradeTerms, inst: Instrument, quote: Quote | None) -> dict:
    notional = terms.quantity * terms.entry
    spread_bps = quote.spread_bps if quote else inst.typical_spread_bps
    commission = notional * inst.fee_bps / 10_000 * 2  # round trip
    spread_cost = notional * spread_bps / 10_000  # pay half on entry + half on exit
    slippage = notional * 2 / 10_000 * 2
    return {"notional": round(notional, 2), "commission_est": round(commission, 2), "spread_cost_est": round(spread_cost, 2),
            "slippage_est": round(slippage, 2), "total_est": round(commission + spread_cost + slippage, 2)}


# ----------------------------------------------------------------- full check


def evaluate(terms: TradeTerms, acct: AccountSnapshot, cfg: RiskConfig, inst: Instrument, quote: Quote | None, *,
             approved_markets: list[str], broker_markets: set[str] = frozenset(),  # type: ignore[assignment]
             blackout: list[str] | None = None, quality_score: int | None = None,
             reference_price: float | None = None, now: datetime | None = None) -> RiskDecision:
    cfg = cfg.clamped()
    v = account_gates(acct, cfg, now)
    mp = market_permitted(terms.asset_class, cfg, approved_markets, broker_markets)
    if mp:
        v.append(mp)
    d = terms.direction
    held_long = any(p.symbol == terms.symbol and p.side == "long" for p in acct.positions)
    if d < 0 and not cfg.allow_short:
        v.append(Violation("SHORT_DISABLED", "Short selling is disabled - bearish setups are informational only"))
    if any(p.symbol == terms.symbol for p in acct.positions) and not (d < 0 and held_long):
        v.append(Violation("DUPLICATE_SYMBOL", f"Already holding a position in {terms.symbol}"))
    if terms.quantity <= 0:
        v.append(Violation("ZERO_SIZE", "Position size rounds to zero under current risk limits"))
    risk_unit = (terms.entry - terms.stop) * d
    if risk_unit <= 0:
        v.append(Violation("BAD_STOP", "Stop-loss is on the wrong side of entry"))
    tps = terms.take_profits
    if not tps or any((tp - terms.entry) * d <= 0 for tp in tps):
        v.append(Violation("BAD_TARGET", "Take-profit targets must be beyond entry"))
    rr = ((tps[0] - terms.entry) * d / risk_unit) if tps and risk_unit > 0 else 0.0
    if rr + 1e-9 < cfg.min_risk_reward:
        v.append(Violation("MIN_RR", f"Risk/reward to TP1 is 1:{rr:.2f} (< 1:{cfg.min_risk_reward})"))
    risk_amt = max(risk_unit, 0) * terms.quantity
    risk_pct = risk_amt / acct.equity * 100 if acct.equity else 100.0
    if risk_pct > cfg.max_risk_per_trade_pct + 1e-6:
        v.append(Violation("MAX_RISK", f"Trade risks {risk_pct:.2f}% of equity (> {cfg.max_risk_per_trade_pct}%)"))
    # Remaining daily-loss headroom: a stop-out must not breach the daily limit.
    headroom = cfg.max_daily_loss_pct / 100 * (acct.start_of_day_equity or acct.equity) + min(acct.daily_pnl, 0)
    if risk_amt > headroom + 1e-6:
        v.append(Violation("DAILY_HEADROOM", f"A stop-out (-{risk_amt:.2f}) would exceed the remaining daily loss allowance ({headroom:.2f})"))
    notional = terms.quantity * terms.entry
    if notional > acct.equity * cfg.max_position_size_pct / 100 + 1e-6:
        v.append(Violation("MAX_POSITION_SIZE", f"Notional {notional:,.2f} exceeds {cfg.max_position_size_pct}% of equity"))
    if acct.exposure + notional > acct.equity * cfg.max_portfolio_exposure_pct / 100 + 1e-6:
        v.append(Violation("MAX_EXPOSURE", f"Portfolio exposure would exceed {cfg.max_portfolio_exposure_pct}% of equity"))
    cash_bp = acct.buying_power if (cfg.allow_margin or cfg.allow_leverage) else min(acct.buying_power, acct.cash)
    if d > 0 and notional > cash_bp + 1e-6:
        v.append(Violation("BUYING_POWER", f"Insufficient cash buying power ({cash_bp:,.2f}) - leverage/margin disabled"))
    if quote is None:
        v.append(Violation("NO_QUOTE", "No live quote available"))
    else:
        if quote.spread_bps > cfg.max_spread_bps:
            v.append(Violation("SPREAD", f"Spread {quote.spread_bps:.1f}bps exceeds max {cfg.max_spread_bps}bps"))
        ref = reference_price or terms.entry
        exec_px = quote.ask if d > 0 else quote.bid
        drift_bps = (exec_px - ref) / ref * 10_000 * d  # adverse drift is positive
        if terms.order_type == "market" and drift_bps > cfg.max_slippage_bps:
            v.append(Violation("SLIPPAGE", f"Price moved {drift_bps:.1f}bps against the approved entry (max {cfg.max_slippage_bps}bps)"))
    if blackout:
        v.append(Violation("NEWS_BLACKOUT", "High-impact event window: " + "; ".join(blackout)))
    if quality_score is not None and quality_score < cfg.min_quality_score:
        v.append(Violation("LOW_QUALITY", f"Setup quality {quality_score} below minimum {cfg.min_quality_score}"))
    metrics = {"risk_amount": round(risk_amt, 2), "risk_pct": round(risk_pct, 4), "rr_tp1": round(rr, 3),
               "notional": round(notional, 2), "daily_loss_headroom": round(headroom, 2)}
    return RiskDecision(not any(x.blocking for x in v), v, metrics)


def validate_config_change(old: RiskConfig, new: RiskConfig, acct: AccountSnapshot) -> list[str]:
    """Prevent loosening risk while the account is in a loss lockout (anti-revenge-trading)."""
    problems = []
    locked = any(g.code in ("DAILY_LOSS_LIMIT", "WEEKLY_LOSS_LIMIT", "CONSECUTIVE_LOSSES") for g in account_gates(acct, old))
    if locked:
        loosened = [k for k in ("max_risk_per_trade_pct", "max_daily_loss_pct", "max_weekly_loss_pct",
                                "max_position_size_pct", "max_portfolio_exposure_pct", "max_consecutive_losses")
                    if getattr(new, k) > getattr(old, k)]
        if new.min_risk_reward < old.min_risk_reward:
            loosened.append("min_risk_reward")
        if loosened:
            problems.append("Cannot loosen " + ", ".join(loosened) + " while a loss limit is active")
    for k, lim in HARD_LIMITS.items():
        if k in RiskConfig.model_fields and k != "min_risk_reward_floor" and getattr(new, k) > lim:
            problems.append(f"{k} exceeds hard limit {lim}")
    return problems
