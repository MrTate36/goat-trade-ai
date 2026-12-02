# Deployment

## 1. Docker Compose (recommended)

```bash
cd goat-trade-ai && cp .env.example .env
```

Fill in `.env`:

- **`POSTGRES_PASSWORD`**
- **`JWT_SECRET`:** `python -c "import secrets;print(secrets.token_urlsafe(48))"`
- **`VAULT_KEY`:** `python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"`
- **`SITE_ADDRESS`:** your domain, such as `trade.example.com`. Caddy fetches TLS certificates for it automatically. Point DNS at the server and open ports 80 and 443.
- **`PUBLIC_APP_URL`:** for example `https://trade.example.com`. Notification links use it.

```bash
cd goat-trade-ai && docker compose up -d --build
```

Services: `db` (PostgreSQL 16), `redis` (rate limiting), `backend` (FastAPI and its workers), `frontend` (Next.js standalone) and `proxy` (Caddy). Caddy routes `/api/*` and `/ws` to the backend and everything else to the frontend, so all of it is one origin.

The schema is created on startup. `db/schema.sql` has the equivalent DDL for review or for managed databases. For later schema changes, add Alembic migrations (`alembic init`, then point `target_metadata` at `app.db.Base.metadata`).

## 2. Going from simulated to real data

Set the following in `.env`, then restart the backend:

```
MARKET_DATA_PROVIDER=real
ALPACA_DATA_KEY_ID=...        # stocks / ETFs / crypto quotes, bars, WebSocket stream, news
ALPACA_DATA_SECRET=...
OANDA_DATA_TOKEN=...          # forex / gold
OANDA_ACCOUNT_ID=...
FINNHUB_API_KEY=...           # optional: economic calendar + news
```

Symbols no configured provider covers become unavailable and are skipped. They are never filled with made-up data. Alpaca's free `iex` feed covers only part of the market; use `ALPACA_DATA_FEED=sip` if your subscription includes it.

## 3. Connecting a broker

In **Settings → Broker connections**:

1. Create **trade-only API keys with withdrawals disabled**.
2. Add the keys as `paper` first. The platform verifies them by reading the account.
3. Run paper trading for a meaningful period.
4. Enable 2FA, add `live` keys (a TOTP code is required) and activate live mode in Settings. You'll need the confirmation phrase.

| Broker | Markets | Status |
|---|---|---|
| Alpaca | stocks, ETFs, crypto | Implemented: bracket orders per take-profit slice, client-order-id idempotency |
| OANDA | forex, metals | Implemented: SL/TP on fill |
| Coinbase, Kraken, Interactive Brokers | – | Adapter stubs that refuse to trade. Implement `brokers/live.py` following `AlpacaBroker` |

## 4. AI explanations

Set `ANTHROPIC_API_KEY`. The default model is `claude-opus-5-5`, with server-side refusal fallback enabled. The AI only explains and chats. Without a key everything else still works.

## 5. Notifications

In **Settings → Notification channels**:

- **Telegram:** create a bot with @BotFather. You need the `bot_token` and your `chat_id`.
- **Discord:** a channel webhook URL.
- **Email:** SMTP host, port, user, password, from address and to address. STARTTLS is used.
- **SMS:** Twilio account SID, auth token, from number and to number.
- **Mobile push:** an [ntfy](https://ntfy.sh) topic URL, either self-hosted or a long random topic name. Subscribe to it in the ntfy app.
- **In-app and browser notifications** are always on.

Every channel has a **Send test** button.

## 6. Operations

- **Kill switch:** the red EMERGENCY STOP button. Halt cancels pending proposals and working orders. Halt + flatten also closes every position at market. Releasing it needs 2FA.
- **Trading halt:** this triggers automatically when a broker call ends in an unknown state. Reconciliation runs every 15 seconds. You can also call `POST /api/reconcile`, then `POST /api/halt/clear` once no unknown orders remain.
- **Scaling:** the scanner, position manager, reconciliation and expiry loops run inside the API process, so run **one backend replica**. To scale out, move the loops into a separate worker container. Every operation is already idempotent and DB-arbitrated. Then swap `services/events.py` for Redis pub/sub.
- **Backups:** dump Postgres daily (`pg_dump`). Store `VAULT_KEY` separately.
- **Logs:** the backend logs to stdout. The audit trail is in the `audit_log` table and visible in Settings.

## 7. Local development

Start the backend:

```bash
cd goat-trade-ai/backend && uvicorn app.main:app --reload --port 8000
```

Start the frontend in another terminal:

```bash
cd goat-trade-ai/frontend && NEXT_PUBLIC_WS_URL=ws://localhost:8000/ws npm run dev
```

Run the tests:

```bash
cd goat-trade-ai/backend && python -m pytest -q
```

API docs are at http://localhost:8000/api/docs. They're disabled when `APP_ENV=production`.
