# Security model

## Principles
1. **The user always controls their money.** No code path creates an order without a valid, single-use approval grant issued to the authenticated owner for the exact terms they saw.
2. **AI explains; it never decides.** The LLM has no tools. Its text is never parsed into prices or sizes. The `execution`, `risk` and `approvals` packages may not import `app.ai`, and a test enforces this.
3. **Fail closed.** Stale data, a feed outage, an unknown broker state, the kill switch or any risk-limit breach blocks trading. Nothing retries an order blindly.

## Approval guarantees
| Threat | Control |
|---|---|
| Silence/inactivity treated as consent | Proposals expire (`APPROVAL_TTL_S`, default 180s) → `expired`. No auto-approve exists. |
| Approving different terms than displayed | UI sends `terms_hash` (SHA-256 of symbol, side, type, qty, entry, stop, targets, allocation, mode, version, id). Mismatch → rejected. Stored terms are re-hashed to detect tampering. |
| Double-click / replay / duplicate orders | Approval is a compare-and-set `pending → approved`. The grant is single-use (`used_at IS NULL` CAS) and expires in 30s. The Order `client_order_id` is unique in the DB and sent to the broker as an idempotency key. |
| Conditions change after approval | Execution re-checks price drift, size, risk, exposure, news blackout and data freshness. On any material change a **new** proposal version is created and must be approved again. |
| Modification sneaking past risk | MODIFY runs the full risk engine and produces a new version that needs its own approval. |
| Network failure mid-submit | The order is committed before the broker call (write-ahead). On timeout it is marked `unknown` and trading is **halted**. Reconciliation looks it up at the broker by client id and either books the fill or marks it never-placed. |
| Approval from notification channels | External messages carry only a link. Approving requires the authenticated web session, plus TOTP for live trades. |

## Authentication
* bcrypt (cost 12, SHA-256 pre-hash), 12+ character passwords, a 5-failure lockout and rate-limited login.
* JWT in an `HttpOnly; SameSite=Strict` cookie (`Secure` in production). State-changing requests also need the `X-Requested-With: goat` header.
* TOTP 2FA. Turning it on is required before live trading is activated, before live broker keys are stored, for every live approval, and to change risk settings or release the kill switch once enabled.
* Single-owner: registration closes after the first account.

## Secrets
* Broker keys, TOTP secrets and notification credentials are encrypted at rest with Fernet (`VAULT_KEY`) and never returned to the browser (only the last 4 characters are shown).
* **Create broker API keys with trading permissions only. Disable withdrawals/transfers.** The codebase has no withdrawal or transfer function for any broker.
* LLM, data and news keys live only in server environment variables.

## Live trading activation
The account needs: 2FA enabled, a verified live broker connection, `MARKET_DATA_PROVIDER=real` (live orders are refused on simulated data), a valid TOTP code, and the typed phrase `I UNDERSTAND THIS USES REAL MONEY`. Switching mode cancels pending proposals.

## Audit
Every login, approval, rejection, order, fill, exit, risk-config change, kill switch and halt is written to `audit_log`. Each row hashes the previous one. `GET /api/audit` verifies the chain and reports the first broken row.

## Hardening checklist for production
- [ ] Set `APP_ENV=production` (refuses to start without `JWT_SECRET`/`VAULT_KEY`, disables API docs).
- [ ] Serve over HTTPS only (Caddy does this automatically for a real domain). Keep `COOKIE_SECURE=true`.
- [ ] Back up `VAULT_KEY` separately from the database.
- [ ] Restrict network access to Postgres/Redis (compose keeps them internal).
- [ ] Enable 2FA immediately after creating the owner account.
- [ ] Use broker IP allow-listing where available.
