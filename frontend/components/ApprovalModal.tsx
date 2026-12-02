"use client";
import { useEffect, useMemo, useState } from "react";
import { errMsg, post } from "@/lib/api";
import { duration, money, px, qty } from "@/lib/format";

export type Proposal = any;

function Countdown({ until }: { until: string }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 500); return () => clearInterval(t); }, []);
  const left = Math.max(0, Math.round((new Date(until).getTime() - now) / 1000));
  return <span className={`num ${left < 30 ? "text-bear" : "text-warn"}`}>{left > 0 ? `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}` : "EXPIRED"}</span>;
}

function Row({ k, v, cls = "" }: { k: string; v: React.ReactNode; cls?: string }) {
  return <div className="flex justify-between gap-3 py-1 border-b border-line/50 text-sm"><span className="text-dim">{k}</span><span className={`num text-right ${cls}`}>{v}</span></div>;
}

export default function ApprovalModal({ p, onClose, onDone, totpEnabled }: {
  p: Proposal; onClose: () => void; onDone: (msg: string, newId?: string) => void; totpEnabled: boolean;
}) {
  const a = p.analysis || {};
  const [mode, setMode] = useState<"review" | "modify">("review");
  const [ack, setAck] = useState(false);
  const [totp, setTotp] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [mod, setMod] = useState({ quantity: String(p.quantity), stop_loss: String(p.stop_loss),
    tp1: String(p.take_profits[0]), tp2: String(p.take_profits[1] ?? ""), tp3: String(p.take_profits[2] ?? ""), order_type: p.order_type, entry_price: String(p.entry_price) });
  const expired = new Date(p.expires_at).getTime() < Date.now();
  const pending = p.status === "pending_approval" && !expired;
  const needTotp = p.mode === "live";
  const notional = p.quantity * p.entry_price;

  const decide = async (action: "approve" | "reject") => {
    setBusy(true); setErr(null);
    try {
      if (action === "approve") {
        const r = await post(`/api/proposals/${p.id}/approve`, { terms_hash: p.terms_hash, confirm: ack, totp_code: totp || undefined });
        onDone(`Order ${r.execution.status.replace("_", " ")} — ${p.side.toUpperCase()} ${qty(r.execution.filled_qty)} ${p.symbol} @ ${px(r.execution.avg_fill_price)}`);
      } else {
        await post(`/api/proposals/${p.id}/reject`, { reason: "Rejected in dashboard" });
        onDone(`Rejected ${p.symbol}. No order was placed.`);
      }
    } catch (e: any) {
      const d = e?.detail;
      if (d?.new_proposal_id) onDone(`Conditions changed — a new version needs your approval. ${d.message}`, d.new_proposal_id);
      else setErr(errMsg(e));
    } finally { setBusy(false); }
  };

  const submitModify = async () => {
    setBusy(true); setErr(null);
    try {
      const tps = [mod.tp1, mod.tp2, mod.tp3].filter(Boolean).map(Number);
      const r = await post(`/api/proposals/${p.id}/modify`, {
        quantity: Number(mod.quantity), stop_loss: Number(mod.stop_loss), take_profits: tps, order_type: mod.order_type,
        entry_price: mod.order_type === "limit" ? Number(mod.entry_price) : undefined,
      });
      onDone("Modified terms saved as a new version. Review and approve it separately.", r.id);
    } catch (e) { setErr(errMsg(e)); } finally { setBusy(false); }
  };

  const tpRows = useMemo(() => p.take_profits.map((tp: number, i: number) => (
    <Row key={i} k={`Take-profit ${i + 1} (${Math.round(p.tp_allocation[i] * 100)}% of qty)`} v={<>{px(tp)} <span className="text-dim">· R {a.risk_reward?.[i]}</span></>} cls="text-bull" />
  )), [p]);

  return (
    <div className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-end sm:items-center justify-center p-0 sm:p-4" onClick={onClose}>
      <div className="panel w-full sm:max-w-3xl max-h-[94vh] overflow-y-auto scroll-thin p-4 sm:p-6 rounded-b-none sm:rounded-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-3">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <span className={`chip ${p.mode === "live" ? "border-bear text-bear" : "border-bull text-bull"}`}>{p.mode.toUpperCase()}</span>
              {a.simulated && <span className="chip border-warn text-warn">SIMULATED DATA</span>}
              {a.drill && <span className="chip border-warn text-warn">DRILL</span>}
              <span className="chip text-dim">v{p.version}</span>
            </div>
            <h2 className="text-xl sm:text-2xl font-bold mt-2">
              <span className={p.side === "buy" ? "text-bull" : "text-bear"}>{p.side.toUpperCase()}</span> {p.symbol}
              <span className="text-dim text-base font-normal"> · {a.name} · {p.timeframe}</span>
            </h2>
          </div>
          <div className="text-right text-xs text-dim">Approval window<br /><Countdown until={p.expires_at} /></div>
        </div>

        <div className="grid sm:grid-cols-2 gap-x-8 mt-4">
          <div>
            <div className="panel-title mb-1">Exact order</div>
            <Row k="Asset" v={`${p.symbol} (${p.asset_class})`} />
            <Row k="Order type" v={p.order_type.toUpperCase()} />
            <Row k="Quantity" v={qty(p.quantity)} />
            <Row k="Current price" v={px(a.current_price)} />
            <Row k="Entry price" v={px(p.entry_price)} />
            <Row k="Notional" v={money(notional)} />
            <Row k="Estimated costs (fees+spread+slippage)" v={money(p.est_costs)} />
            <Row k="Stop-loss" v={px(p.stop_loss)} cls="text-bear" />
            {tpRows}
          </div>
          <div>
            <div className="panel-title mb-1 mt-4 sm:mt-0">Risk & outcome</div>
            <Row k="Estimated loss if stopped" v={money(-a.est_loss)} cls="text-bear" />
            <Row k="Estimated profit (all targets)" v={money(a.est_profit)} cls="text-bull" />
            <Row k="Risk-to-reward (TP1)" v={`1 : ${a.risk_reward?.[0]}`} />
            <Row k="Account risk" v={`${a.risk?.metrics?.risk_pct?.toFixed(2)}% of equity`} />
            <Row k="Market direction" v={a.direction} cls={a.direction === "bullish" ? "text-bull" : "text-bear"} />
            <Row k="Market regime" v={a.market_regime} />
            <Row k="Estimated duration" v={a.est_duration_seconds ? duration(a.est_duration_seconds) : "—"} />
            <Row k="Setup quality" v={<span className="font-bold">{p.quality_score}/100</span>} />
            <p className="text-[11px] text-warn mt-1">{a.quality_score_note}</p>
          </div>
        </div>

        <div className="mt-4">
          <div className="panel-title mb-1">Strategies & technical analysis</div>
          <div className="flex flex-wrap gap-1 mb-2">{(a.strategy_titles || []).map((s: string) => <span key={s} className="chip text-bull border-bull/40">{s}</span>)}</div>
          <ul className="text-sm space-y-1 list-disc pl-5 text-[#c5e3d6]">{(a.technical_explanation || []).map((t: string, i: number) => <li key={i}>{t}</li>)}</ul>
          {p.explanation && <p className="text-sm mt-2 p-3 rounded-lg bg-panel-2 border border-line"><span className="text-bull font-semibold">AI analyst: </span>{p.explanation}</p>}
        </div>

        <div className="mt-4">
          <div className="panel-title mb-1 text-bear">Reasons this trade could fail</div>
          <ul className="text-sm space-y-1 list-disc pl-5 text-[#f3c3cc]">{(a.failure_reasons || []).map((t: string, i: number) => <li key={i}>{t}</li>)}</ul>
        </div>

        {a.evidence?.length > 0 && (
          <div className="mt-4 overflow-x-auto scroll-thin">
            <div className="panel-title mb-1">Out-of-sample evidence (walk-forward, incl. costs)</div>
            <table className="data num">
              <thead><tr><th>Strategy</th><th>Trades</th><th>Win%</th><th>PF</th><th>Exp (R)</th><th>Sharpe</th><th>MaxDD%</th></tr></thead>
              <tbody>{a.evidence.map((e: any) => (
                <tr key={e.strategy}><td>{e.strategy}</td><td>{e.trades}</td><td>{(e.win_rate * 100).toFixed(0)}</td><td>{e.profit_factor}</td>
                  <td>{e.expectancy_r?.toFixed(2)}</td><td>{e.sharpe}</td><td>{e.max_drawdown_pct}</td></tr>))}</tbody>
            </table>
          </div>
        )}

        <div className="mt-4 text-xs text-dim">
          Protective orders included in this approval: stop-loss at <span className="num text-bear">{px(p.stop_loss)}</span> and take-profits at{" "}
          <span className="num text-bull">{p.take_profits.map((t: number) => px(t)).join(" / ")}</span>. Only these may execute automatically.
          Market conditions and account risk are re-validated before submission; if anything material changes you will be asked again.
          <div className="mt-1 break-all">Terms fingerprint: <span className="num">{p.terms_hash.slice(0, 24)}…</span></div>
        </div>

        {err && <div className="mt-3 p-3 rounded-lg border border-bear text-bear text-sm">{err}</div>}

        {!pending ? (
          <div className="mt-4 flex justify-between items-center">
            <span className="chip text-dim">Status: {expired && p.status === "pending_approval" ? "expired" : p.status}</span>
            <button className="btn btn-ghost" onClick={onClose}>Close</button>
          </div>
        ) : mode === "review" ? (
          <div className="mt-4 space-y-3">
            <label className="flex gap-2 items-start text-sm cursor-pointer">
              <input type="checkbox" className="mt-1 accent-emerald-500" checked={ack} onChange={(e) => setAck(e.target.checked)} />
              <span>I have reviewed the exact asset, order type, quantity, entry, costs, stop-loss and take-profit orders above and I authorise this single order{p.mode === "live" ? " with REAL MONEY" : " in paper trading"}.</span>
            </label>
            {(needTotp || totpEnabled) && (
              <input className="input num !w-44" inputMode="numeric" maxLength={6} placeholder={needTotp ? "2FA code (required)" : "2FA code (if required)"} value={totp} onChange={(e) => setTotp(e.target.value.replace(/\D/g, ""))} />
            )}
            <div className="grid grid-cols-3 gap-2">
              <button className="btn btn-primary" disabled={!ack || busy || (needTotp && totp.length !== 6)} onClick={() => decide("approve")}>APPROVE TRADE</button>
              <button className="btn btn-danger" disabled={busy} onClick={() => decide("reject")}>REJECT TRADE</button>
              <button className="btn btn-ghost" disabled={busy} onClick={() => setMode("modify")}>MODIFY TRADE</button>
            </div>
          </div>
        ) : (
          <div className="mt-4 space-y-3">
            <div className="grid grid-cols-2 sm:grid-cols-3 gap-2 text-xs">
              {([["quantity", "Quantity"], ["stop_loss", "Stop-loss"], ["tp1", "TP1"], ["tp2", "TP2"], ["tp3", "TP3"]] as const).map(([k, l]) => (
                <label key={k} className="space-y-1"><span className="text-dim">{l}</span>
                  <input className="input num" value={(mod as any)[k]} onChange={(e) => setMod({ ...mod, [k]: e.target.value })} /></label>
              ))}
              <label className="space-y-1"><span className="text-dim">Order type</span>
                <select className="input" value={mod.order_type} onChange={(e) => setMod({ ...mod, order_type: e.target.value })}>
                  <option value="market">market</option><option value="limit">limit</option></select></label>
              {mod.order_type === "limit" && (
                <label className="space-y-1"><span className="text-dim">Limit price</span>
                  <input className="input num" value={mod.entry_price} onChange={(e) => setMod({ ...mod, entry_price: e.target.value })} /></label>
              )}
            </div>
            <p className="text-xs text-dim">Modified terms are checked by the risk engine and saved as a new version that needs its own approval.</p>
            <div className="flex gap-2">
              <button className="btn btn-primary" disabled={busy} onClick={submitModify}>Save new version</button>
              <button className="btn btn-ghost" onClick={() => setMode("review")}>Back</button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
