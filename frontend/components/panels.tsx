"use client";
import { useState } from "react";
import { del, errMsg, post } from "@/lib/api";
import { usePoll } from "@/lib/hooks";
import { ago, money, pct, px, qty, signed, tone } from "@/lib/format";

export function StatCards({ acct }: { acct: any }) {
  if (!acct) return <div className="panel p-4 text-dim text-sm">Loading account…</div>;
  const cards = [
    { k: "Account equity", v: money(acct.equity) },
    { k: "Buying power", v: money(Math.min(acct.buying_power, acct.cash)), sub: "cash only — no margin" },
    { k: "Daily P&L", v: signed(acct.daily_pnl), sub: pct(acct.daily_pnl_pct), cls: tone(acct.daily_pnl) },
    { k: "Unrealized", v: signed(acct.unrealized), cls: tone(acct.unrealized) },
    { k: "Exposure", v: money(acct.exposure), sub: `${acct.positions?.length ?? 0} open` },
    { k: "Realized (week)", v: signed(acct.realized_week), cls: tone(acct.realized_week) },
  ];
  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-2 sm:gap-3">
      {cards.map((c) => (
        <div key={c.k} className="panel px-3 py-2.5">
          <div className="panel-title !text-[10px]">{c.k}</div>
          <div className={`num text-lg sm:text-xl font-semibold mt-0.5 ${c.cls || "text-white"}`}>{c.v}</div>
          {c.sub && <div className={`text-[11px] num ${c.cls || "text-dim"}`}>{c.sub}</div>}
        </div>
      ))}
    </div>
  );
}

export function GatesBanner({ acct, onRelease }: { acct: any; onRelease: () => void }) {
  if (!acct?.gates?.length) return null;
  return (
    <div className="panel p-3 border-warn/60 text-sm flex flex-wrap items-center gap-2">
      <span className="chip border-warn text-warn">NEW TRADES PAUSED</span>
      <span className="text-[#f8d9a0]">{acct.gates.join(" · ")}</span>
      {acct.kill_switch && <button className="btn btn-ghost ml-auto !py-1" onClick={onRelease}>Release kill switch</button>}
    </div>
  );
}

const statusTone: Record<string, string> = {
  pending_approval: "text-warn border-warn", filled: "text-bull border-bull", partially_filled: "text-bull border-bull",
  rejected: "text-dim", expired: "text-dim", superseded: "text-dim", canceled: "text-dim", blocked: "text-bear border-bear",
  failed: "text-bear border-bear", unknown: "text-bear border-bear", executing: "text-warn border-warn",
};

export function ApprovalsPanel({ proposals, onOpen, onDrill, drillable }: { proposals: any[]; onOpen: (p: any) => void; onDrill: () => void; drillable: boolean }) {
  const pending = proposals.filter((p) => p.status === "pending_approval" && new Date(p.expires_at) > new Date());
  const recent = proposals.filter((p) => !pending.includes(p)).slice(0, 6);
  return (
    <div className="panel p-3">
      <div className="flex items-center justify-between mb-2">
        <div className="panel-title">Pending trade approvals</div>
        {pending.length > 0 && <span className="chip border-warn text-warn pulse">{pending.length} awaiting you</span>}
      </div>
      {pending.length === 0 && (
        <div className="text-sm text-dim py-2">
          No qualified opportunities right now. The scanner only proposes trades when several independent, out-of-sample-validated
          strategies agree and every risk rule passes — it never forces a trade.
          {drillable && <button className="btn btn-ghost !py-1 mt-2 w-full" onClick={onDrill}>Run a paper approval drill</button>}
        </div>
      )}
      <div className="space-y-2">
        {pending.map((p) => (
          <button key={p.id} onClick={() => onOpen(p)} className="w-full text-left rounded-xl border border-warn/50 bg-panel-2 p-3 hover:border-bull transition">
            <div className="flex justify-between items-center">
              <span className="font-bold"><span className={p.side === "buy" ? "text-bull" : "text-bear"}>{p.side.toUpperCase()}</span> {p.symbol}</span>
              <span className="chip num">{p.quality_score}/100</span>
            </div>
            <div className="text-xs text-dim num mt-1">{qty(p.quantity)} @ {px(p.entry_price)} · SL {px(p.stop_loss)} · TP1 {px(p.take_profits[0])}</div>
            <div className="text-xs mt-1 flex justify-between"><span className="text-dim">{p.timeframe} · {p.analysis?.strategy_titles?.slice(0, 2).join(", ")}</span><span className="text-warn">Review →</span></div>
          </button>
        ))}
      </div>
      {recent.length > 0 && (
        <div className="mt-3">
          <div className="panel-title !text-[10px] mb-1">Recent decisions</div>
          {recent.map((p) => (
            <button key={p.id} onClick={() => onOpen(p)} className="w-full flex justify-between text-xs py-1 border-b border-line/40 hover:text-white">
              <span className="num">{p.side.toUpperCase()} {p.symbol} v{p.version}</span>
              <span className={`chip !py-0 ${statusTone[p.status] || ""}`}>{p.status.replace("_", " ")}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

export function SignalsFeed({ onSymbol }: { onSymbol: (s: string) => void }) {
  const { data, reload } = usePoll<any>("/api/market/scanner", 15000);
  const [busy, setBusy] = useState(false);
  const feed = data?.feed || [];
  const run = async () => { setBusy(true); try { await post("/api/market/scanner/run"); await reload(); } finally { setBusy(false); } };
  const icon: Record<string, string> = { proposed: "text-bull", blocked: "text-bear", no_setup: "text-dim", stale_data: "text-warn",
    data_unavailable: "text-warn", account_gate: "text-warn", duplicate: "text-dim", insufficient_data: "text-warn" };
  return (
    <div className="panel p-3">
      <div className="flex items-center justify-between mb-2">
        <div className="panel-title">AI market scanner</div>
        <button className="btn btn-ghost !py-1 !px-2 text-xs" disabled={busy} onClick={run}>{busy ? "Scanning…" : "Scan now"}</button>
      </div>
      <div className="text-[11px] text-dim mb-2">Last run {data?.state?.last_run ? ago(data.state.last_run) : "—"} · {data?.state?.duration_s ?? "—"}s</div>
      <div className="max-h-[320px] overflow-y-auto scroll-thin space-y-1">
        {feed.length === 0 && <div className="text-sm text-dim">Waiting for the first scan…</div>}
        {feed.slice(0, 80).map((r: any, i: number) => (
          <button key={i} onClick={() => r.symbol !== "*" && onSymbol(r.symbol)} className="w-full text-left text-xs py-1.5 border-b border-line/40 hover:bg-panel-2 px-1 rounded">
            <div className="flex justify-between">
              <span className="num font-semibold">{r.symbol} <span className="text-dim">{r.timeframe}</span></span>
              <span className={icon[r.status] || "text-dim"}>{r.status.replace("_", " ")}{r.score != null ? ` · ${r.score}` : ""}</span>
            </div>
            {r.direction && <div className={r.direction === "bullish" ? "text-bull" : "text-bear"}>{r.direction} · {r.strategies?.join(", ")}</div>}
            {r.detail && <div className="text-dim whitespace-normal">{r.detail}</div>}
            {r.votes?.length > 0 && !r.direction && (
              <div className="text-dim whitespace-normal">Signals: {r.votes.map((v: any) => `${v.name}${v.direction > 0 ? "↑" : "↓"}${v.qualified ? "✓" : "✗"}`).join(" ")}</div>
            )}
          </button>
        ))}
      </div>
      <div className="text-[10px] text-dim mt-2">✓ = passed walk-forward out-of-sample qualification on this market, ✗ = not qualified (ignored).</div>
    </div>
  );
}

export function PositionsPanel({ onSelect }: { onSelect: (p: any) => void }) {
  const { data } = usePoll<any[]>("/api/positions?status=open", 3000);
  const rows = data || [];
  return (
    <div className="overflow-x-auto scroll-thin">
      {rows.length === 0 ? <div className="text-sm text-dim p-3">No open positions.</div> : (
        <table className="data num">
          <thead><tr><th>Symbol</th><th>Side</th><th>Qty</th><th>Entry</th><th>Mark</th><th>Unrealized</th><th>Stop</th><th>Targets</th><th>Realized</th><th>Mode</th></tr></thead>
          <tbody>{rows.map((p) => (
            <tr key={p.id} className="cursor-pointer hover:bg-panel-2" onClick={() => onSelect(p)}>
              <td className="font-semibold">{p.symbol}</td><td className={p.side === "long" ? "text-bull" : "text-bear"}>{p.side}</td>
              <td>{qty(p.quantity)}</td><td>{px(p.avg_entry)}</td><td>{px(p.mark)}</td><td className={tone(p.unrealized)}>{signed(p.unrealized)}</td>
              <td className="text-bear">{px(p.stop_loss)}</td>
              <td>{p.take_profits.map((t: number, i: number) => <span key={i} className={p.tp_filled?.[i] ? "line-through text-dim mr-1" : "text-bull mr-1"}>{px(t)}</span>)}</td>
              <td className={tone(p.realized_pnl)}>{signed(p.realized_pnl)}</td><td>{p.mode}</td>
            </tr>))}</tbody>
        </table>
      )}
    </div>
  );
}

export function HistoryPanel() {
  const { data } = usePoll<any[]>("/api/positions?status=closed", 15000);
  const rows = data || [];
  const total = rows.reduce((s, r) => s + r.realized_pnl, 0);
  const wins = rows.filter((r) => r.realized_pnl > 0).length;
  return (
    <div className="overflow-x-auto scroll-thin">
      <div className="text-xs text-dim p-2 num">Closed trades: {rows.length} · Win rate: {rows.length ? ((wins / rows.length) * 100).toFixed(0) : "—"}% · Net: <span className={tone(total)}>{signed(total)}</span></div>
      <table className="data num">
        <thead><tr><th>Closed</th><th>Symbol</th><th>Side</th><th>Qty</th><th>Entry</th><th>Exit reason</th><th>P&L</th><th>Fees</th><th>Strategy</th></tr></thead>
        <tbody>{rows.map((p) => (
          <tr key={p.id}><td>{p.closed_at ? new Date(p.closed_at).toLocaleString() : ""}</td><td>{p.symbol}</td><td>{p.side}</td><td>{qty(p.initial_quantity)}</td>
            <td>{px(p.avg_entry)}</td><td>{p.exit_reason}</td><td className={tone(p.realized_pnl)}>{signed(p.realized_pnl)}</td><td>{p.fees.toFixed(2)}</td>
            <td className="max-w-[200px] truncate">{p.strategy}</td></tr>))}</tbody>
      </table>
    </div>
  );
}

export function OrdersPanel() {
  const { data } = usePoll<any[]>("/api/orders", 5000);
  return (
    <div className="overflow-x-auto scroll-thin">
      <table className="data num">
        <thead><tr><th>Time</th><th>Symbol</th><th>Role</th><th>Side</th><th>Type</th><th>Qty</th><th>Filled</th><th>Avg</th><th>Status</th><th>Client ID</th></tr></thead>
        <tbody>{(data || []).map((o) => (
          <tr key={o.id}><td>{new Date(o.created_at).toLocaleTimeString()}</td><td>{o.symbol}</td><td>{o.role}</td><td>{o.side}</td><td>{o.type}</td>
            <td>{qty(o.quantity)}</td><td>{qty(o.filled_qty)}</td><td>{px(o.avg_fill_price)}</td>
            <td className={o.status === "unknown" || o.status === "rejected" ? "text-bear" : ""} title={o.error || ""}>{o.status}</td>
            <td className="text-dim text-[11px]">{o.client_order_id}</td></tr>))}</tbody>
      </table>
    </div>
  );
}

export function Heatmap({ onSymbol }: { onSymbol: (s: string) => void }) {
  const [tf, setTf] = useState("1d");
  const { data } = usePoll<any[]>(`/api/market/heatmap?timeframe=${tf}`, 30000, [tf]);
  const groups: Record<string, any[]> = {};
  (data || []).forEach((r) => (groups[r.asset_class] ||= []).push(r));
  const bg = (c: number) => {
    const a = Math.min(Math.abs(c) / 3, 1) * 0.75 + 0.1;
    return c >= 0 ? `rgba(16,185,129,${a})` : `rgba(244,63,94,${a})`;
  };
  return (
    <div className="p-2 space-y-3">
      <div className="flex gap-1">{["1h", "4h", "1d"].map((t) => <button key={t} onClick={() => setTf(t)} className={`chip ${tf === t ? "border-bull text-bull" : "text-dim"}`}>{t} change</button>)}</div>
      {Object.entries(groups).map(([g, rows]) => (
        <div key={g}>
          <div className="panel-title !text-[10px] mb-1">{g}</div>
          <div className="grid grid-cols-3 sm:grid-cols-5 lg:grid-cols-8 gap-1.5">
            {rows.map((r) => (
              <button key={r.symbol} onClick={() => onSymbol(r.symbol)} style={{ background: bg(r.change_pct) }} className="rounded-lg p-2 text-left hover:ring-1 ring-white/50">
                <div className="text-xs font-bold text-white">{r.symbol}</div>
                <div className="num text-[11px] text-white/90">{pct(r.change_pct)}</div>
              </button>
            ))}
          </div>
        </div>
      ))}
      {data?.[0]?.simulated && <div className="text-[11px] text-warn">Heatmap computed from SIMULATED data.</div>}
    </div>
  );
}

export function CalendarPanel() {
  const { data, reload } = usePoll<any[]>("/api/market/calendar", 60000);
  const news = usePoll<any>("/api/market/news", 300000);
  const [f, setF] = useState({ ts: "", title: "", country: "US", impact: "high", category: "fomc" });
  const [err, setErr] = useState<string | null>(null);
  const add = async () => {
    setErr(null);
    try { await post("/api/market/calendar", { ...f, ts: new Date(f.ts).toISOString() }); setF({ ...f, title: "", ts: "" }); reload(); }
    catch (e) { setErr(errMsg(e)); }
  };
  return (
    <div className="grid lg:grid-cols-2 gap-4 p-2">
      <div>
        <div className="panel-title mb-2">Economic calendar (next 7 days)</div>
        <p className="text-xs text-dim mb-2">High-impact events block new recommendations and executions for affected markets during the configured blackout window. Events come from a connected provider (FINNHUB_API_KEY) or are entered by you below — none are invented.</p>
        <table className="data">
          <thead><tr><th>Time</th><th>Event</th><th>Ctry</th><th>Impact</th><th>Source</th><th></th></tr></thead>
          <tbody>{(data || []).map((e) => (
            <tr key={e.id}><td className="num">{new Date(e.ts).toLocaleString()}</td><td className="whitespace-normal">{e.title}</td><td>{e.country}</td>
              <td className={e.impact === "high" ? "text-bear" : e.impact === "medium" ? "text-warn" : "text-dim"}>{e.impact}</td><td>{e.source}</td>
              <td>{e.source === "manual" && <button className="text-dim hover:text-bear" onClick={async () => { await del(`/api/market/calendar/${e.id}`); reload(); }}>✕</button>}</td></tr>))}</tbody>
        </table>
        {(data || []).length === 0 && <div className="text-sm text-dim py-2">No events loaded.</div>}
        <div className="grid grid-cols-2 sm:grid-cols-5 gap-2 mt-3">
          <input className="input sm:col-span-2" type="datetime-local" value={f.ts} onChange={(e) => setF({ ...f, ts: e.target.value })} />
          <input className="input sm:col-span-3" placeholder="e.g. FOMC rate decision" value={f.title} onChange={(e) => setF({ ...f, title: e.target.value })} />
          <select className="input" value={f.country} onChange={(e) => setF({ ...f, country: e.target.value })}>{["US", "EU", "UK", "JP", "CRYPTO", "GLOBAL"].map((c) => <option key={c}>{c}</option>)}</select>
          <select className="input" value={f.impact} onChange={(e) => setF({ ...f, impact: e.target.value })}>{["high", "medium", "low"].map((c) => <option key={c}>{c}</option>)}</select>
          <select className="input" value={f.category} onChange={(e) => setF({ ...f, category: e.target.value })}>{["fomc", "rates", "inflation", "employment", "earnings", "crypto", "other"].map((c) => <option key={c}>{c}</option>)}</select>
          <button className="btn btn-primary sm:col-span-2" disabled={!f.ts || !f.title} onClick={add}>Add event</button>
        </div>
        {err && <div className="text-bear text-xs mt-1">{err}</div>}
      </div>
      <div>
        <div className="panel-title mb-2">Market news</div>
        {!news.data?.connected ? (
          <div className="text-sm text-dim">No news source connected. Set ALPACA_DATA_KEY_ID/SECRET or FINNHUB_API_KEY on the server to stream real headlines. Nothing is shown rather than anything made up.</div>
        ) : (
          <div className="space-y-2 max-h-[420px] overflow-y-auto scroll-thin">
            {news.data.items.map((n: any, i: number) => (
              <a key={i} href={n.url} target="_blank" rel="noopener noreferrer" className="block text-sm border-b border-line/40 pb-1 hover:text-bull">
                {n.headline}<div className="text-[11px] text-dim">{n.source} · {n.ts ? ago(n.ts) : ""}</div>
              </a>))}
          </div>
        )}
      </div>
    </div>
  );
}

export function NotificationsBell({ items, onRead }: { items: any[]; onRead: () => void }) {
  const [open, setOpen] = useState(false);
  const unread = items.filter((n) => !n.read).length;
  return (
    <div className="relative">
      <button className="btn btn-ghost !px-2.5 relative" onClick={() => { setOpen(!open); if (!open && unread) onRead(); }} aria-label="Notifications">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M18 8a6 6 0 10-12 0c0 7-3 9-3 9h18s-3-2-3-9M13.7 21a2 2 0 01-3.4 0" /></svg>
        {unread > 0 && <span className="absolute -top-1 -right-1 bg-bear text-white text-[10px] rounded-full px-1.5 num">{unread}</span>}
      </button>
      {open && (
        <div className="absolute right-0 mt-2 w-[min(92vw,380px)] panel p-2 z-40 max-h-[60vh] overflow-y-auto scroll-thin">
          {items.length === 0 && <div className="text-sm text-dim p-2">No notifications.</div>}
          {items.map((n) => (
            <a key={n.id} href={n.link || "#"} className="block p-2 border-b border-line/40 hover:bg-panel-2 rounded">
              <div className="text-sm font-semibold">{n.title}</div>
              <div className="text-xs text-dim whitespace-pre-line line-clamp-4">{n.body}</div>
              <div className="text-[10px] text-dim mt-0.5">{ago(n.created_at)}</div>
            </a>
          ))}
        </div>
      )}
    </div>
  );
}
