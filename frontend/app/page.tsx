"use client";
import { Suspense, useCallback, useEffect, useMemo, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import ApprovalModal from "@/components/ApprovalModal";
import Chat from "@/components/Chat";
import PriceChart, { Levels } from "@/components/PriceChart";
import { ApprovalsPanel, CalendarPanel, GatesBanner, Heatmap, HistoryPanel, NotificationsBell, OrdersPanel, PositionsPanel, SignalsFeed, StatCards } from "@/components/panels";
import { StrategyLab } from "@/components/research";
import { RiskPanel, SettingsPanel } from "@/components/settings";
import { api, errMsg, post } from "@/lib/api";
import { useLiveEvents, usePoll } from "@/lib/hooks";

const TABS = ["positions", "history", "orders", "heatmap", "calendar", "strategies", "risk", "settings"] as const;
type Tab = (typeof TABS)[number];

function Dashboard() {
  const router = useRouter();
  const params = useSearchParams();
  const [me, setMe] = useState<any>(null);
  const [symbol, setSymbol] = useState("BTC/USD");
  const [tab, setTab] = useState<Tab>((params.get("tab") as Tab) || "positions");
  const [open, setOpen] = useState<any>(null);
  const [levels, setLevels] = useState<Levels>(null);
  const [toast, setToast] = useState<{ t: string; ok: boolean } | null>(null);
  const [quotes, setQuotes] = useState<Record<string, any>>({});
  const [killOpen, setKillOpen] = useState(false);

  const account = usePoll<any>("/api/account", 5000);
  const proposals = usePoll<any[]>("/api/proposals", 10000);
  const notes = usePoll<any[]>("/api/notifications", 30000);
  const instruments = usePoll<any[]>("/api/market/instruments", 0);
  const symbols = useMemo(() => (instruments.data || []).filter((i) => i.available).map((i) => i.symbol), [instruments.data]);

  const loadMe = useCallback(() => api("/api/auth/me").then(setMe).catch(() => router.replace("/login")), [router]);
  useEffect(() => { loadMe(); }, [loadMe]);

  const connected = useLiveEvents((event, data) => {
    if (event === "quotes") setQuotes(data);
    if (event === "proposal") proposals.reload();
    if (event === "positions") account.reload();
    if (event === "notification") {
      notes.reload();
      if (data.kind === "approval_request") proposals.reload();
      if ("Notification" in window && Notification.permission === "granted" && document.hidden) new Notification(data.title, { body: data.body });
    }
  });

  useEffect(() => { if ("Notification" in window && Notification.permission === "default") Notification.requestPermission(); }, []);

  // Deep link: /?proposal=<id>
  useEffect(() => {
    const pid = params.get("proposal");
    if (pid) api(`/api/proposals/${pid}`).then(selectProposal).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params]);

  const selectProposal = (p: any) => {
    setOpen(p);
    setSymbol(p.symbol);
    setLevels({ entry: p.entry_price, stop: p.stop_loss, targets: p.take_profits, label: `${p.side.toUpperCase()} ${p.symbol} proposal` });
  };

  const say = (t: string, ok = true) => { setToast({ t, ok }); setTimeout(() => setToast(null), 7000); };

  const drill = async () => {
    try { const p = await post("/api/proposals/drill", { symbol, timeframe: "15m" }); proposals.reload(); selectProposal(p); }
    catch (e) { say(errMsg(e), false); }
  };

  const kill = async (flatten: boolean) => {
    try { const r = await post("/api/kill-switch", { flatten, reason: "Dashboard emergency stop" }); say(`Emergency stop active. Canceled ${r.canceled_proposals} proposals, closed ${r.closed_positions} positions.`, false); }
    catch (e) { say(errMsg(e), false); }
    setKillOpen(false); account.reload(); proposals.reload();
  };

  const release = async () => {
    const code = me?.totp_enabled ? prompt("2FA code to release the kill switch") : undefined;
    try { await post("/api/kill-switch/release", { mode: "paper", totp_code: code || undefined }); say("Kill switch released."); account.reload(); }
    catch (e) { say(errMsg(e), false); }
  };

  const acct = account.data;
  const pendingCount = (proposals.data || []).filter((p) => p.status === "pending_approval" && new Date(p.expires_at) > new Date()).length;

  return (
    <div className="min-h-screen">
      <header className="sticky top-0 z-30 backdrop-blur-md bg-ink/80 border-b border-line">
        <div className="max-w-[1680px] mx-auto px-3 sm:px-5 py-2.5 flex items-center gap-2 sm:gap-3">
          <div className="flex items-center gap-2">
            <div className="w-8 h-8 rounded-lg bg-gradient-to-br from-emerald-400 to-emerald-700 grid place-items-center text-black font-black shadow-[0_0_20px_rgba(16,245,160,0.35)]">G</div>
            <div className="leading-tight hidden sm:block"><div className="font-extrabold tracking-wide">GOAT <span className="text-bull">TRADE AI</span></div>
              <div className="text-[10px] text-dim tracking-widest">INTELLIGENT MARKET ASSISTANT</div></div>
          </div>
          <span className={`chip ${acct?.mode === "live" ? "border-bear text-bear" : "border-bull text-bull"}`}>{(acct?.mode || "paper").toUpperCase()}</span>
          {acct?.simulated_data && <span className="chip border-warn text-warn hidden sm:inline-flex">SIMULATED DATA</span>}
          <span className={`chip hidden md:inline-flex ${connected ? "text-bull" : "text-bear"}`}>● {connected ? "live feed" : "reconnecting"}</span>
          <div className="ml-auto flex items-center gap-2">
            {pendingCount > 0 && <span className="chip border-warn text-warn pulse num">{pendingCount} approval{pendingCount > 1 ? "s" : ""}</span>}
            <NotificationsBell items={notes.data || []} onRead={async () => { await post("/api/notifications/read"); notes.reload(); }} />
            <button className="btn btn-danger !px-3 font-black tracking-wide" onClick={() => setKillOpen(true)}>⏻ <span className="hidden sm:inline">EMERGENCY STOP</span></button>
            <button className="btn btn-ghost !px-2.5 text-xs hidden sm:block" onClick={async () => { await post("/api/auth/logout"); router.replace("/login"); }}>Log out</button>
          </div>
        </div>
      </header>

      <main className="max-w-[1680px] mx-auto px-3 sm:px-5 py-4 space-y-3">
        <GatesBanner acct={acct} onRelease={release} />
        <StatCards acct={acct} />
        <div className="grid xl:grid-cols-[1fr_400px] gap-3">
          <div className="space-y-3 min-w-0">
            <PriceChart symbol={symbol} symbols={symbols.length ? symbols : [symbol]} onSymbol={(s) => { setSymbol(s); setLevels(null); }}
              levels={levels} liveQuote={quotes[symbol]?.last} />
            <div className="panel">
              <div className="flex overflow-x-auto scroll-thin border-b border-line">
                {TABS.map((t) => (
                  <button key={t} onClick={() => setTab(t)} className={`px-4 py-2.5 text-xs uppercase tracking-widest font-semibold whitespace-nowrap ${tab === t ? "text-bull border-b-2 border-bull" : "text-dim hover:text-white"}`}>{t}</button>
                ))}
              </div>
              <div className="p-1 sm:p-2">
                {tab === "positions" && <PositionsPanel onSelect={(p) => { setSymbol(p.symbol); setLevels({ entry: p.avg_entry, stop: p.stop_loss, targets: p.take_profits, label: `${p.side} position` }); }} />}
                {tab === "history" && <HistoryPanel />}
                {tab === "orders" && <OrdersPanel />}
                {tab === "heatmap" && <Heatmap onSymbol={setSymbol} />}
                {tab === "calendar" && <CalendarPanel />}
                {tab === "strategies" && <StrategyLab symbols={symbols} />}
                {tab === "risk" && <RiskPanel totpEnabled={!!me?.totp_enabled} />}
                {tab === "settings" && <SettingsPanel me={me} onChanged={() => { loadMe(); account.reload(); }} symbols={symbols} />}
              </div>
            </div>
          </div>
          <aside className="space-y-3">
            <ApprovalsPanel proposals={proposals.data || []} onOpen={selectProposal} onDrill={drill} drillable={acct?.mode === "paper" && !!acct?.simulated_data} />
            <SignalsFeed onSymbol={(s) => { setSymbol(s); setLevels(null); }} />
            <Chat />
          </aside>
        </div>
        <footer className="text-[11px] text-dim text-center py-4">
          GOAT Trade AI provides analysis tools, not financial advice. Trading involves substantial risk of loss. No trade is ever placed without your explicit approval.
        </footer>
      </main>

      {open && (
        <ApprovalModal p={open} totpEnabled={!!me?.totp_enabled} onClose={() => setOpen(null)}
          onDone={async (m, newId) => {
            say(m, !newId);
            setOpen(null);
            await proposals.reload();
            account.reload();
            if (newId) api(`/api/proposals/${newId}`).then(selectProposal);
          }} />
      )}

      {killOpen && (
        <div className="fixed inset-0 z-50 bg-black/80 grid place-items-center p-4" onClick={() => setKillOpen(false)}>
          <div className="panel p-5 max-w-md w-full border-bear" onClick={(e) => e.stopPropagation()}>
            <h3 className="text-xl font-black text-bear">Emergency stop</h3>
            <p className="text-sm mt-2">Immediately halts all new trading, cancels pending proposals and working orders.</p>
            <div className="grid gap-2 mt-4">
              <button className="btn btn-danger" onClick={() => kill(false)}>Halt trading (keep positions & their stops)</button>
              <button className="btn btn-danger !bg-red-800" onClick={() => kill(true)}>Halt + close ALL open positions at market</button>
              <button className="btn btn-ghost" onClick={() => setKillOpen(false)}>Cancel</button>
            </div>
          </div>
        </div>
      )}

      {toast && (
        <div className={`fixed bottom-4 left-1/2 -translate-x-1/2 z-50 panel px-4 py-3 text-sm max-w-[92vw] ${toast.ok ? "border-bull text-bull" : "border-warn text-warn"}`}>{toast.t}</div>
      )}
    </div>
  );
}

export default function Page() {
  return <Suspense><Dashboard /></Suspense>;
}
