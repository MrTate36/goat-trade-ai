"use client";
import { useState } from "react";
import { api, errMsg, post, put } from "@/lib/api";
import { usePoll } from "@/lib/hooks";
import { money, pct } from "@/lib/format";

const fmt = (v: any, d = 2) => (v === null || v === undefined ? "—" : typeof v === "number" ? v.toFixed(d) : String(v));

function EquitySpark({ equity }: { equity: number[] }) {
  if (!equity?.length) return null;
  const min = Math.min(...equity), max = Math.max(...equity);
  const w = 600, h = 90;
  const pts = equity.map((v, i) => `${(i / (equity.length - 1)) * w},${h - ((v - min) / (max - min || 1)) * h}`).join(" ");
  const up = equity[equity.length - 1] >= equity[0];
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-24" preserveAspectRatio="none">
      <polyline points={pts} fill="none" stroke={up ? "#10b981" : "#f43f5e"} strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

export function StrategyLab({ symbols }: { symbols: string[] }) {
  const [sym, setSym] = useState("SPY");
  const [tf, setTf] = useState("1h");
  const [board, setBoard] = useState<any>(null);
  const [bt, setBt] = useState<any>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const strategies = usePoll<any[]>("/api/research/strategies", 0);
  const suggestions = usePoll<any[]>("/api/research/suggestions", 0);

  const runBoard = async () => {
    setBusy("board"); setErr(null);
    try { setBoard(await api(`/api/research/leaderboard?symbol=${encodeURIComponent(sym)}&timeframe=${tf}`)); } catch (e) { setErr(errMsg(e)); } finally { setBusy(null); }
  };
  const runBt = async (strategy: string) => {
    setBusy(strategy); setErr(null);
    try { setBt(await post("/api/research/backtest", { symbol: sym, timeframe: tf, strategy, walk_forward: true })); } catch (e) { setErr(errMsg(e)); } finally { setBusy(null); }
  };
  const genSuggestions = async () => {
    setBusy("suggest"); setErr(null);
    try { await post("/api/research/suggestions/generate", { symbols: [sym, "AAPL", "BTC/USD"], timeframe: tf }); suggestions.reload(); } catch (e) { setErr(errMsg(e)); } finally { setBusy(null); }
  };

  return (
    <div className="p-2 space-y-4">
      <div className="flex flex-wrap gap-2 items-center">
        <select className="input !w-auto" value={sym} onChange={(e) => setSym(e.target.value)}>{symbols.map((s) => <option key={s}>{s}</option>)}</select>
        <select className="input !w-auto" value={tf} onChange={(e) => setTf(e.target.value)}>{["5m", "15m", "30m", "1h", "4h", "1d"].map((s) => <option key={s}>{s}</option>)}</select>
        <button className="btn btn-primary" disabled={!!busy} onClick={runBoard}>{busy === "board" ? "Testing 16 strategies…" : "Walk-forward all strategies"}</button>
        <button className="btn btn-ghost" disabled={!!busy} onClick={genSuggestions}>{busy === "suggest" ? "Optimising…" : "Suggest improvements"}</button>
      </div>
      <p className="text-xs text-dim">Each strategy is tested independently with fees, spread and slippage. Parameters are chosen on in-sample data only and scored on the following unseen segment (anchored walk-forward, 4 folds). Only strategies that pass out-of-sample thresholds can contribute to live recommendations.</p>
      {err && <div className="text-bear text-sm">{err}</div>}

      {board && (
        <div className="overflow-x-auto scroll-thin">
          <div className="text-xs text-dim mb-1">{board.symbol} · {board.timeframe} {board.simulated && <span className="text-warn">· SIMULATED DATA</span>}</div>
          <table className="data num">
            <thead><tr><th>Strategy</th><th>Family</th><th>OOS trades</th><th>Win%</th><th>Net P&L</th><th>PF</th><th>Exp (R)</th><th>Sharpe</th><th>MaxDD%</th><th>Avg win</th><th>Avg loss</th><th>Status</th><th></th></tr></thead>
            <tbody>{board.rows.map((r: any) => (
              <tr key={r.strategy}>
                <td className="font-semibold">{r.title}</td><td className="text-dim">{r.family}</td><td>{r.oos.trades}</td><td>{(r.oos.win_rate * 100).toFixed(0)}</td>
                <td className={r.oos.net_pnl >= 0 ? "text-bull" : "text-bear"}>{money(r.oos.net_pnl)}</td><td>{fmt(r.oos.profit_factor)}</td>
                <td className={r.oos.expectancy_r > 0 ? "text-bull" : "text-bear"}>{fmt(r.oos.expectancy_r, 3)}</td><td>{fmt(r.oos.sharpe)}</td>
                <td>{fmt(r.oos.max_drawdown_pct)}</td><td>{fmt(r.oos.avg_win)}</td><td>{fmt(r.oos.avg_loss)}</td>
                <td title={r.reasons.join("\n")}>{r.qualified ? <span className="chip border-bull text-bull">QUALIFIED</span> : <span className="chip text-dim">not qualified</span>}</td>
                <td><button className="text-xs text-bull hover:underline" disabled={!!busy} onClick={() => runBt(r.strategy)}>{busy === r.strategy ? "…" : "details"}</button></td>
              </tr>))}</tbody>
          </table>
        </div>
      )}

      {bt && (
        <div className="panel p-3">
          <div className="flex justify-between flex-wrap gap-2"><div className="font-semibold">{bt.strategy} · {bt.symbol} {bt.timeframe}</div>
            <div className="text-xs text-dim num">fees {bt.costs.fee_bps}bps · spread {bt.costs.spread_bps}bps · slippage {bt.costs.slippage_bps}bps</div></div>
          <EquitySpark equity={bt.full_period.equity} />
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-sm num mt-2">
            {[["Full-period (in-sample) return", pct(bt.full_period.metrics.return_pct)], ["Walk-forward OOS trades", bt.walk_forward?.default_oos.trades],
              ["OOS profit factor", fmt(bt.walk_forward?.default_oos.profit_factor)], ["OOS expectancy", `${fmt(bt.walk_forward?.default_oos.expectancy_r, 3)}R`],
              ["OOS max drawdown", `${fmt(bt.walk_forward?.default_oos.max_drawdown_pct)}%`], ["In-sample expectancy", `${fmt(bt.walk_forward?.in_sample.expectancy_r, 3)}R`],
              ["Total fees (full)", money(bt.full_period.metrics.total_fees)], ["Avg bars held", bt.full_period.metrics.avg_bars_held]].map(([k, v]) => (
              <div key={k as string}><div className="text-dim text-[11px]">{k}</div><div>{v}</div></div>))}
          </div>
          <div className="mt-3 overflow-x-auto scroll-thin">
            <div className="panel-title !text-[10px] mb-1">Performance by market condition (OOS)</div>
            <table className="data num"><thead><tr><th>Regime</th><th>Trades</th><th>Win%</th><th>Exp (R)</th><th>Net</th></tr></thead>
              <tbody>{Object.entries(bt.walk_forward?.default_oos.by_regime || {}).map(([k, v]: any) => (
                <tr key={k}><td>{k}</td><td>{v.trades}</td><td>{(v.win_rate * 100).toFixed(0)}</td><td className={v.expectancy_r > 0 ? "text-bull" : "text-bear"}>{v.expectancy_r.toFixed(3)}</td><td>{money(v.net_pnl)}</td></tr>))}</tbody></table>
          </div>
          <p className="text-[11px] text-warn mt-2">{bt.note} Past performance — especially on {bt.simulated ? "simulated data" : "limited samples"} — does not predict future results.</p>
        </div>
      )}

      <div>
        <div className="panel-title mb-2">Strategy improvement suggestions (require your approval)</div>
        {(suggestions.data || []).length === 0 && <div className="text-sm text-dim">No suggestions yet.</div>}
        {(suggestions.data || []).map((s) => (
          <div key={s.id} className="border border-line rounded-xl p-3 mb-2 text-sm">
            <div className="flex justify-between flex-wrap gap-2"><span className="font-semibold">{s.strategy}</span><span className="chip">{s.status}</span></div>
            <div className="num text-xs mt-1">current {JSON.stringify(s.current)} → proposed <span className="text-bull">{JSON.stringify(s.proposed)}</span></div>
            <div className="num text-xs text-dim">OOS total R: {s.evidence.total_oos_R_current} → {s.evidence.total_oos_R_proposed}{s.evidence.data_simulated ? " (simulated data)" : ""}</div>
            <p className="text-xs mt-1">{s.rationale}</p>
            {s.status === "pending" && (
              <div className="flex gap-2 mt-2">
                <button className="btn btn-primary !py-1" onClick={async () => { await post(`/api/research/suggestions/${s.id}/decide`, { approve: true }); suggestions.reload(); strategies.reload(); }}>Deploy change</button>
                <button className="btn btn-ghost !py-1" onClick={async () => { await post(`/api/research/suggestions/${s.id}/decide`, { approve: false }); suggestions.reload(); }}>Reject</button>
              </div>
            )}
          </div>
        ))}
      </div>

      <div>
        <div className="panel-title mb-2">Deployed strategies</div>
        <div className="grid sm:grid-cols-2 lg:grid-cols-4 gap-2">
          {(strategies.data || []).map((s) => (
            <label key={s.name} className="flex items-center justify-between gap-2 border border-line rounded-lg px-3 py-2 text-sm">
              <span><span className="font-semibold">{s.title}</span><br /><span className="text-[11px] text-dim">{s.family} · v{s.version}</span></span>
              <input type="checkbox" className="accent-emerald-500" checked={s.enabled} onChange={async (e) => { await put(`/api/research/strategies/${s.name}`, { enabled: e.target.checked }); strategies.reload(); }} />
            </label>
          ))}
        </div>
      </div>
    </div>
  );
}
