# GOAT Trade AI — Intelligent Market Trading Assistant

A working, mobile-friendly trading platform that scans markets, validates strategies out-of-sample, builds fully-specified trade plans, and **executes only after the account owner explicitly approves each order**. The goal is capital protection, disciplined trading and transparent analysis. It does not promise profits.

> **Status out of the box:** paper trading on **clearly labelled simulated market data**. Every simulated price, chart, backtest and proposal is marked `SIMULATED`. To use real prices, paste free Alpaca paper-trading keys into **Settings**. Approved trades then go to your Alpaca paper account (see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#2-connect-alpaca-for-real-prices-and-paper-orders)).

---

## What's inside

| Layer | What it does | Where |
|---|---|---|
| **Market scanner** | Scans your watchlist × timeframes (1m–1d) on closed candles; only markets you approve *and* your broker supports | `backend/app/signals/scanner.py` |
| **Strategy engine** | 16 deterministic strategies: SMC break of structure, fair value gaps, order blocks, liquidity sweeps, support/resistance, supply/demand, Fibonacci, breakout-retest, trend following, MA crossover, RSI, MACD, VWAP, Bollinger, z-score mean reversion, volume breakout | `backend/app/strategies/library.py` |
| **Backtesting** | Event-driven, next-bar-open fills, fees + spread + slippage, stop assumed first on ambiguous bars; win rate, net P&L, max drawdown, profit factor, avg win/loss, Sharpe, expectancy, performance by market regime | `backend/app/backtest/engine.py` |
| **Walk-forward validation** | Anchored 4-fold walk-forward; parameters picked in-sample, scored on unseen data. Only strategies that pass out-of-sample thresholds can vote | `backend/app/backtest/walkforward.py` |
| **Confluence** | Needs ≥3 *qualified* strategies from ≥2 independent families agreeing, with no qualified strategy disagreeing. Otherwise: no trade | `scanner._pick_direction` |
| **Trade plan** | Entry, stop, 3 targets, size, est. profit/loss, R:R, costs, duration, 0–100 quality score (explicitly *not* a win probability), reasons it could fail | `backend/app/signals/plan.py` |
| **Risk engine** | Rule-based, deterministic and separate from the AI. Covers per-trade, daily and weekly loss limits, positions, size, exposure, min R:R, spread, slippage, daily profit target, consecutive-loss cooldown, news blackout and the kill switch. Leverage, margin, shorting, options and futures are off by default. It never uses martingale sizing | `backend/app/risk/engine.py` |
| **Approval workflow** | APPROVE / REJECT / MODIFY; hash-bound terms, compare-and-set, single-use 30s grant, expiry, re-approval on material change | `backend/app/approvals/service.py` |
| **Execution engine** | Isolated from AI (enforced by test). Verifies grant server-side, re-validates data freshness + risk, write-ahead order log, idempotent client IDs, reconciliation, trading halt on unknown broker state | `backend/app/execution/engine.py` |
| **Brokers** | Built-in paper simulator (with partial-fill / reject / network-failure injection), Alpaca paper + live (whole-share bracket orders for stocks, engine-managed exits for crypto, fill sync), OANDA (FX/metals). Coinbase / Kraken / IBKR are declared but refuse to trade until implemented | `backend/app/brokers/` |
| **Market data** | Simulated provider; Alpaca REST + WebSocket; OANDA REST. Unsupported symbols raise `DataUnavailable` and are never invented | `backend/app/marketdata/` |
| **News & calendar** | Real sources only (Alpaca news, Finnhub calendar/news) plus events you enter. High-impact events block trading in affected markets. ATR-shock volatility detection | `backend/app/news/service.py` |
| **AI (Claude)** | Explains proposals, answers questions in the chat and classifies the sentiment of *real* headlines. It has no tools and can't touch orders or risk. Without an API key the app falls back to deterministic text | `backend/app/ai/llm.py` |
| **Notifications** | In-app (WebSocket + browser), Telegram, Discord, email (SMTP), SMS (Twilio), mobile push (ntfy). Messages link to the app and **never** contain an approve action | `backend/app/notifications/dispatcher.py` |
| **Security** | bcrypt, HttpOnly SameSite=Strict JWT cookie, CSRF header, TOTP 2FA, Fernet-encrypted secrets, rate limiting (Redis or memory), lockout, hash-chained audit log | `backend/app/security/`, `backend/app/audit.py` |
| **Dashboard** | Next.js + Tailwind, black/emerald UI. Candlestick charts with EMA/VWAP/Bollinger overlays and entry/stop/target lines, approvals, scanner feed, positions, history, orders, heatmap, calendar/news, strategy lab, risk settings, settings/2FA/brokers/channels, audit log, chatbot, emergency stop | `frontend/` |

## Quick start (local, paper + simulated data)

Backend (Python 3.11+):

```bash
cd goat-trade-ai/backend && pip install -r requirements.txt
```

```bash
cd goat-trade-ai/backend && uvicorn app.main:app --port 8000
```

Frontend (Node 20+), in another terminal:

```bash
cd goat-trade-ai/frontend && npm install
```

```bash
cd goat-trade-ai/frontend && NEXT_PUBLIC_WS_URL=ws://localhost:8000/ws npm run dev
```

Open http://localhost:3000. The first visit creates the single owner account. Registration then closes. The scanner is deliberately strict, so on random-walk data it usually finds nothing. Use **"Run a paper approval drill"** to try the full approve → execute → stop/target flow. Drills are clearly labelled, paper-only and still risk-checked.

Full stack with Postgres, Redis and a TLS reverse proxy:

```bash
cd goat-trade-ai && cp .env.example .env
```

```bash
cd goat-trade-ai && docker compose up -d --build
```

## Tests

```bash
cd goat-trade-ai/backend && python -m pytest -q
```

There are 75 tests. They cover:

- **No look-ahead:** for all 16 strategies, a signal is identical with or without future bars.
- **Backtester:** costs, and the conservative fill when stop and target are hit in the same bar.
- **Risk engine:** every rule, plus the no-martingale and no-loosening-during-lockout guarantees.
- **AI isolation:** execution, risk and approvals never import the AI module.
- **Workflow:** approve-once, double-click/duplicate blocked, explicit confirmation required, terms mismatch, rejected, expired (silence ≠ consent), single-use grant, forged grant, modify → new version, modify can't bypass risk, price drift → re-approval.
- **Failure handling:** stale data, feed outage, broker rejection, network failure before and after the broker accepts (halt → reconcile → no duplicate), partial fill → completion.
- **Positions:** automatic stop and take-profit legs.
- **Controls:** kill switch with flatten, daily loss limit.
- **Security:** CSRF, unauthenticated access, 2FA for live, audit tamper detection, secrets never returned.
- **Scanner:** confluence rules and end-to-end scan.
- **Alpaca** (against an in-memory stand-in for Alpaca's API that enforces its order rules):
  - stock trades use whole-share brackets, and take-profit and stop fills are booked exactly once
  - crypto trades get no brackets and exactly one engine exit order
  - unfilled entries are picked up later
  - outages block trading before any order is sent
  - the kill switch cancels bracket legs and flattens
  - the price ticker never polls Alpaca's REST API

## How a trade happens

```
scanner ──► strategies (closed bar) ──► OOS-qualified votes ──► confluence ──► trade plan ──► risk engine
                                                                                               │ allowed?
                                                         notification (link only) ◄── proposal (terms_hash, expires_at)
                                                                                               │
user reviews exact terms in authenticated UI ──► APPROVE (+2FA for live) ──► compare-and-set ──► single-use grant
                                                                                               │
execution engine: verify grant ► mode/live checks ► fresh quote (not stale, not simulated for live)
                  ► risk re-check vs current account ► drift? ⇒ new proposal, ask again
                  ► write-ahead Order(client_order_id) ► broker.submit ► fills ► protective legs
                  broker timeout ⇒ order UNKNOWN, trading HALTED until reconciliation resolves it
```

## Honest limitations

- The simulated feed is a regime-switching random walk. Strategies that "qualify" on it do so by chance. Multiple-testing bias is real even on real data, so treat qualification as a filter, not proof.
- Coinbase, Kraken and Interactive Brokers adapters are stubs that refuse to trade. Options chains aren't modelled, so options are never proposed.
- The Alpaca integration is tested against a local stand-in for Alpaca's API, built from Alpaca's API as I know it. Alpaca's documentation site was unreachable from the build environment. Run the in-app **test** button and a few small paper trades before relying on it.
- Background workers run in-process, so run one backend replica (see DEPLOYMENT for scaling).
- This is software, not financial advice. Test thoroughly in paper mode before risking money.

See **[docs/SECURITY.md](docs/SECURITY.md)** and **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**.
