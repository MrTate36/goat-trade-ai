"use client";
import { useEffect, useState } from "react";
import { del, errMsg, post, put } from "@/lib/api";
import { usePoll } from "@/lib/hooks";

const LABELS: Record<string, [string, string]> = {
  max_risk_per_trade_pct: ["Max risk per trade", "% of equity"],
  max_daily_loss_pct: ["Max daily loss", "% of equity"],
  max_weekly_loss_pct: ["Max weekly loss", "% of equity"],
  max_open_positions: ["Max open positions", "count"],
  max_position_size_pct: ["Max position size", "% of equity (notional)"],
  min_risk_reward: ["Minimum risk:reward", "to TP1 (1:x)"],
  max_portfolio_exposure_pct: ["Max portfolio exposure", "% of equity"],
  max_spread_bps: ["Max spread", "bps"],
  max_slippage_bps: ["Max slippage / price drift", "bps"],
  daily_profit_target_pct: ["Daily profit target", "% (stop for the day)"],
  max_consecutive_losses: ["Consecutive-loss protection", "losses before cooldown"],
  loss_cooldown_hours: ["Cooldown", "hours"],
  min_quality_score: ["Minimum setup quality", "0-100"],
  news_blackout_before_min: ["News blackout before", "minutes"],
  news_blackout_after_min: ["News blackout after", "minutes"],
};
const TOGGLES: Record<string, string> = {
  allow_short: "Short selling", allow_leverage: "Leverage", allow_margin: "Margin", allow_options: "Options", allow_futures: "Futures",
};

export function RiskPanel({ totpEnabled }: { totpEnabled: boolean }) {
  const { data, reload } = usePoll<any>("/api/risk", 0);
  const [cfg, setCfg] = useState<any>(null);
  const [totp, setTotp] = useState("");
  const [msg, setMsg] = useState<{ ok: boolean; t: string } | null>(null);
  useEffect(() => { if (data) setCfg(data.config); }, [data]);
  if (!cfg) return <div className="p-3 text-dim text-sm">Loading…</div>;
  const save = async () => {
    setMsg(null);
    try { await put("/api/risk", { config: cfg, totp_code: totp || undefined }); setMsg({ ok: true, t: "Risk settings saved." }); reload(); }
    catch (e) { setMsg({ ok: false, t: errMsg(e) }); }
  };
  return (
    <div className="p-2 space-y-4">
      <p className="text-xs text-dim">This rule engine is deterministic and separate from the AI. The AI cannot change it. Values are clamped to hard limits; loosening is blocked while a loss limit is active. Position size never increases after losses (no martingale).</p>
      <div className="grid sm:grid-cols-2 lg:grid-cols-3 gap-3">
        {Object.entries(LABELS).map(([k, [l, unit]]) => (
          <label key={k} className="text-sm space-y-1">
            <span className="flex justify-between"><span>{l}</span><span className="text-[11px] text-dim">{unit}{data?.hard_limits?.[k] ? ` · max ${data.hard_limits[k]}` : ""}</span></span>
            <input className="input num" type="number" step="any" value={cfg[k] ?? ""} onChange={(e) => setCfg({ ...cfg, [k]: e.target.value === "" ? null : Number(e.target.value) })} />
          </label>
        ))}
      </div>
      <div>
        <div className="panel-title mb-2">High-risk features (off by default)</div>
        <div className="flex flex-wrap gap-2">
          {Object.entries(TOGGLES).map(([k, l]) => (
            <label key={k} className={`chip cursor-pointer !py-1 ${cfg[k] ? "border-bear text-bear" : "text-dim"}`}>
              <input type="checkbox" className="accent-rose-500" checked={cfg[k]} onChange={(e) => setCfg({ ...cfg, [k]: e.target.checked })} /> {l} {cfg[k] ? "ENABLED" : "disabled"}
            </label>
          ))}
        </div>
      </div>
      <div className="flex flex-wrap gap-2 items-center">
        {totpEnabled && <input className="input num !w-40" placeholder="2FA code" value={totp} onChange={(e) => setTotp(e.target.value)} />}
        <button className="btn btn-primary" onClick={save}>Save risk settings</button>
        {msg && <span className={`text-sm ${msg.ok ? "text-bull" : "text-bear"}`}>{msg.t}</span>}
      </div>
    </div>
  );
}

export function SettingsPanel({ me, onChanged, symbols }: { me: any; onChanged: () => void; symbols: string[] }) {
  const settings = usePoll<any>("/api/settings", 0);
  const brokers = usePoll<any>("/api/brokers", 0);
  const channels = usePoll<any>("/api/notification-channels", 0);
  const audit = usePoll<any>("/api/audit?limit=50", 0);
  const [msg, setMsg] = useState<string | null>(null);
  const [twofa, setTwofa] = useState<{ uri: string; secret: string } | null>(null);
  const [code, setCode] = useState("");
  const [bk, setBk] = useState({ broker: "alpaca", environment: "paper", key_id: "", secret: "", totp_code: "" });
  const [ch, setCh] = useState<{ channel: string; config: Record<string, string> }>({ channel: "telegram", config: {} });
  const [live, setLive] = useState({ totp_code: "", confirmation_phrase: "" });
  const [testResult, setTestResult] = useState<any>(null);
  const s = settings.data;
  const run = async (fn: () => Promise<any>, ok: string) => {
    setMsg(null);
    try { await fn(); setMsg(`✓ ${ok}`); settings.reload(); brokers.reload(); channels.reload(); onChanged(); } catch (e) { setMsg(`✗ ${errMsg(e)}`); }
  };
  if (!s) return <div className="p-3 text-dim text-sm">Loading…</div>;
  const toggle = (arr: string[], v: string) => (arr.includes(v) ? arr.filter((x) => x !== v) : [...arr, v]);

  return (
    <div className="p-2 grid lg:grid-cols-2 gap-6">
      {msg && <div className={`lg:col-span-2 text-sm ${msg.startsWith("✓") ? "text-bull" : "text-bear"}`}>{msg}</div>}

      <section className="space-y-2">
        <div className="panel-title">Trading mode</div>
        <div className="text-sm">Current: <span className={`chip ${s.mode === "live" ? "border-bear text-bear" : "border-bull text-bull"}`}>{s.mode.toUpperCase()}</span></div>
        {s.mode === "paper" ? (
          <div className="space-y-2 border border-bear/40 rounded-xl p-3">
            <p className="text-xs text-dim">Live trading uses real money. Requirements: 2FA enabled, a verified live broker connection, a real market-data feed, and the confirmation phrase.</p>
            <input className="input num" placeholder="2FA code" value={live.totp_code} onChange={(e) => setLive({ ...live, totp_code: e.target.value })} />
            <input className="input" placeholder="I UNDERSTAND THIS USES REAL MONEY" value={live.confirmation_phrase} onChange={(e) => setLive({ ...live, confirmation_phrase: e.target.value })} />
            <button className="btn btn-danger" onClick={() => run(() => post("/api/mode", { mode: "live", ...live }), "Live trading activated")}>Activate live trading</button>
          </div>
        ) : (
          <button className="btn btn-ghost" onClick={() => run(() => post("/api/mode", { mode: "paper" }), "Switched to paper trading")}>Switch back to paper</button>
        )}
      </section>

      <section className="space-y-2">
        <div className="panel-title">Market data & paper execution</div>
        <div className="text-sm">Active price feed:{" "}
          <span className={`chip ${s.active_feed_simulated ? "border-warn text-warn" : "border-bull text-bull"}`}>{s.active_feed_simulated ? "SIMULATED" : s.active_feed}</span></div>
        {!s.alpaca_connected ? (
          <p className="text-xs text-dim">Connect your Alpaca keys below (paper keys are free at alpaca.markets) to switch from simulated prices to real US stock, ETF and crypto prices.</p>
        ) : (
          <div className="space-y-2">
            <div className="flex flex-wrap gap-2 items-center text-sm">
              <span className="text-dim w-28">Data source</span>
              {(["simulated", "alpaca"] as const).map((v) => (
                <button key={v} className={`chip !py-1 ${s.data_source === v ? "border-bull text-bull" : "text-dim"}`}
                  onClick={() => run(() => put("/api/settings", { data_source: v }), v === "alpaca" ? "Now using real Alpaca prices" : "Back to simulated prices")}>
                  {v === "alpaca" ? "Alpaca (real prices)" : "Simulated"}</button>))}
            </div>
            <div className="flex flex-wrap gap-2 items-center text-sm">
              <span className="text-dim w-28">Paper orders go to</span>
              {(["internal", "alpaca"] as const).map((v) => (
                <button key={v} disabled={v === "alpaca" && !s.alpaca_paper_connected}
                  className={`chip !py-1 ${s.paper_broker === v ? "border-bull text-bull" : "text-dim"}`}
                  onClick={() => run(() => put("/api/settings", { paper_broker: v }), v === "alpaca" ? "Paper orders now go to your Alpaca paper account" : "Paper orders use the built-in simulator")}>
                  {v === "alpaca" ? "Alpaca paper account" : "Built-in simulator"}</button>))}
            </div>
            <p className="text-[11px] text-dim">Alpaca stock orders are placed as broker-side brackets (whole shares). Alpaca has no crypto brackets, so for crypto this app watches your approved stop/targets and sends the closing order. Changing these cancels pending proposals.</p>
          </div>
        )}
      </section>

      <section className="space-y-2">
        <div className="panel-title">Two-factor authentication</div>
        {me?.totp_enabled ? <div className="text-bull text-sm">2FA is enabled.</div> : (
          <div className="space-y-2">
            {!twofa ? <button className="btn btn-primary" onClick={async () => { const r = await post("/api/auth/2fa/setup"); setTwofa({ uri: r.otpauth_uri, secret: r.secret }); }}>Set up 2FA</button> : (
              <>
                <p className="text-xs text-dim">Add this secret to your authenticator app (or open the otpauth link on your phone), then enter the 6-digit code.</p>
                <div className="num text-sm break-all p-2 rounded bg-panel-2 border border-line">{twofa.secret}</div>
                <a className="text-xs text-bull break-all" href={twofa.uri}>{twofa.uri}</a>
                <div className="flex gap-2"><input className="input num !w-40" value={code} onChange={(e) => setCode(e.target.value)} placeholder="123456" />
                  <button className="btn btn-primary" onClick={() => run(() => post("/api/auth/2fa/enable", { code }), "2FA enabled")}>Verify</button></div>
              </>
            )}
          </div>
        )}
      </section>

      <section className="space-y-2">
        <div className="panel-title">Markets you approve for trading</div>
        <div className="flex flex-wrap gap-2">{s.all_markets.map((m: string) => (
          <button key={m} className={`chip !py-1 ${s.approved_markets.includes(m) ? "border-bull text-bull" : "text-dim"}`}
            onClick={() => run(() => put("/api/settings", { approved_markets: toggle(s.approved_markets, m) }), "Markets updated")}>{m}</button>))}</div>
        <p className="text-[11px] text-dim">A market is scanned only if you approve it AND the connected broker supports it. Options/futures additionally need the derivatives toggles in Risk.</p>
        <div className="panel-title mt-3">Timeframes scanned</div>
        <div className="flex flex-wrap gap-2">{s.all_timeframes.map((t: string) => (
          <button key={t} className={`chip !py-1 num ${s.timeframes.includes(t) ? "border-bull text-bull" : "text-dim"}`}
            onClick={() => run(() => put("/api/settings", { timeframes: toggle(s.timeframes, t) }), "Timeframes updated")}>{t}</button>))}</div>
        <div className="panel-title mt-3">Watchlist</div>
        <div className="flex flex-wrap gap-1.5">{symbols.map((sym) => (
          <button key={sym} className={`chip num ${s.watchlist.includes(sym) ? "border-bull text-bull" : "text-dim"}`}
            onClick={() => run(() => put("/api/settings", { watchlist: toggle(s.watchlist, sym) }), "Watchlist updated")}>{sym}</button>))}</div>
        <label className="flex gap-2 text-sm mt-2"><input type="checkbox" className="accent-emerald-500" checked={s.require_totp_for_paper_approval}
          onChange={(e) => run(() => put("/api/settings", { require_totp_for_paper_approval: e.target.checked }), "Saved")} /> Require 2FA code for paper approvals too</label>
      </section>

      <section className="space-y-2">
        <div className="panel-title">Broker connections</div>
        <p className="text-[11px] text-dim">Keys are verified, encrypted at rest on the server and never sent back to the browser. Create keys with <b>trading permissions only — withdrawals disabled</b>.</p>
        {(brokers.data?.connected || []).map((c: any) => (
          <div key={c.id} className="flex justify-between text-sm border border-line rounded-lg px-3 py-2">
            <span>{c.broker} · {c.environment} · key {c.key_hint}</span>
            <span className="flex gap-3">
              <button className="text-bull text-xs" onClick={() => run(async () => setTestResult(await post(`/api/brokers/${c.id}/test`)), "Connection works")}>test</button>
              <button className="text-bear text-xs" onClick={() => run(() => del(`/api/brokers/${c.id}`), "Removed")}>remove</button>
            </span>
          </div>))}
        {testResult && (
          <div className="text-xs num border border-bull/40 rounded-lg p-2 space-y-0.5">
            <div>{testResult.broker} {testResult.environment}: equity {testResult.account.equity.toLocaleString()} · cash {testResult.account.cash.toLocaleString()}</div>
            {Object.entries(testResult.quotes || {}).map(([k, q]: any) => <div key={k}>{k}: {q.error ? <span className="text-bear">{q.error}</span> : `${q.bid} / ${q.ask} (${q.source})`}</div>)}
            <div className="text-dim">Read-only check — no order was placed.</div>
          </div>
        )}
        <div className="grid grid-cols-2 gap-2">
          <select className="input" value={bk.broker} onChange={(e) => setBk({ ...bk, broker: e.target.value })}>
            {Object.entries(brokers.data?.available || {}).map(([k, v]: any) => <option key={k} value={k}>{k}{v.implemented ? "" : " (coming soon)"} — {v.markets.join("/")}</option>)}
          </select>
          <select className="input" value={bk.environment} onChange={(e) => setBk({ ...bk, environment: e.target.value })}><option>paper</option><option>live</option></select>
          <input className="input" placeholder={bk.broker === "oanda" ? "API token" : "API key ID"} value={bk.key_id} onChange={(e) => setBk({ ...bk, key_id: e.target.value })} autoComplete="off" />
          <input className="input" type="password" placeholder={bk.broker === "oanda" ? "Account ID" : "API secret"} value={bk.secret} onChange={(e) => setBk({ ...bk, secret: e.target.value })} autoComplete="off" />
          {bk.environment === "live" && <input className="input num" placeholder="2FA code" value={bk.totp_code} onChange={(e) => setBk({ ...bk, totp_code: e.target.value })} />}
          <button className="btn btn-primary" onClick={() => run(async () => { await post("/api/brokers", bk); setBk({ ...bk, key_id: "", secret: "", totp_code: "" }); }, "Broker connected")}>Connect</button>
        </div>
      </section>

      <section className="space-y-2">
        <div className="panel-title">Notification channels</div>
        <p className="text-[11px] text-dim">Alerts include the full analysis and a link back here. Trades can only be approved inside this authenticated app — never from a message.</p>
        <div className="flex flex-wrap gap-1.5">{Object.keys(channels.data?.fields || {}).map((c) => {
          const conf = channels.data.configured.find((x: any) => x.channel === c);
          return <button key={c} className={`chip !py-1 ${ch.channel === c ? "border-bull text-bull" : conf ? "text-white" : "text-dim"}`} onClick={() => setCh({ channel: c, config: {} })}>{c}{conf ? " ✓" : ""}</button>;
        })}<span className="chip text-bull border-bull">in-app ✓</span></div>
        <div className="grid grid-cols-2 gap-2">
          {(channels.data?.fields?.[ch.channel] || []).map((f: string) => (
            <input key={f} className="input" placeholder={f} type={/token|password|secret/.test(f) ? "password" : "text"} value={ch.config[f] || ""}
              onChange={(e) => setCh({ ...ch, config: { ...ch.config, [f]: e.target.value } })} autoComplete="off" />))}
        </div>
        <div className="flex gap-2">
          <button className="btn btn-primary" onClick={() => run(() => post("/api/notification-channels", ch), `${ch.channel} saved`)}>Save</button>
          <button className="btn btn-ghost" onClick={() => run(() => post(`/api/notification-channels/${ch.channel}/test`), "Test sent")}>Send test</button>
        </div>
      </section>

      <section className="space-y-2 lg:col-span-2">
        <div className="panel-title">Audit log {audit.data && (audit.data.chain_valid ? <span className="text-bull normal-case">· hash chain verified</span> : <span className="text-bear normal-case">· CHAIN BROKEN at #{audit.data.broken_at}</span>)}</div>
        <div className="max-h-72 overflow-auto scroll-thin">
          <table className="data num"><thead><tr><th>#</th><th>Time</th><th>Actor</th><th>Action</th><th>Details</th><th>Hash</th></tr></thead>
            <tbody>{(audit.data?.entries || []).map((a: any) => (
              <tr key={a.id}><td>{a.id}</td><td>{new Date(a.ts).toLocaleString()}</td><td>{a.actor}</td><td>{a.action}</td>
                <td className="max-w-[340px] truncate text-dim" title={JSON.stringify(a.payload)}>{JSON.stringify(a.payload)}</td><td className="text-dim">{a.hash}</td></tr>))}</tbody></table>
        </div>
      </section>
    </div>
  );
}
