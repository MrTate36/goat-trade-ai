"use client";
import { useRef, useState } from "react";
import { errMsg, post } from "@/lib/api";

type Msg = { role: "user" | "assistant"; content: string };

export default function Chat() {
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  const send = async (text?: string) => {
    const q = (text ?? input).trim();
    if (!q || busy) return;
    const history = msgs;
    setMsgs([...history, { role: "user", content: q }]);
    setInput("");
    setBusy(true);
    try {
      const r = await post("/api/ai/chat", { message: q, history });
      setMsgs((m) => [...m, { role: "assistant", content: r.reply }]);
    } catch (e) {
      setMsgs((m) => [...m, { role: "assistant", content: `Error: ${errMsg(e)}` }]);
    } finally {
      setBusy(false);
      setTimeout(() => end.current?.scrollIntoView({ behavior: "smooth" }), 50);
    }
  };
  const starters = ["Explain my pending trade", "What is my current risk exposure?", "Why were recent setups blocked?"];
  return (
    <div className="panel p-3 flex flex-col">
      <div className="panel-title mb-1">AI trading analyst</div>
      <p className="text-[11px] text-dim mb-2">Explains signals using platform data only. It cannot place, approve or modify trades.</p>
      <div className="flex-1 min-h-[160px] max-h-[340px] overflow-y-auto scroll-thin space-y-2 text-sm">
        {msgs.length === 0 && (
          <div className="flex flex-wrap gap-1.5">{starters.map((s) => <button key={s} className="chip text-dim hover:text-bull" onClick={() => send(s)}>{s}</button>)}</div>
        )}
        {msgs.map((m, i) => (
          <div key={i} className={`rounded-xl px-3 py-2 whitespace-pre-wrap ${m.role === "user" ? "bg-bull/15 border border-bull/30 ml-6" : "bg-panel-2 border border-line mr-6"}`}>{m.content}</div>
        ))}
        {busy && <div className="text-dim text-xs">Analysing…</div>}
        <div ref={end} />
      </div>
      <form className="flex gap-2 mt-2" onSubmit={(e) => { e.preventDefault(); send(); }}>
        <input className="input" placeholder="Ask about signals, risk, positions…" value={input} onChange={(e) => setInput(e.target.value)} maxLength={4000} />
        <button className="btn btn-primary" disabled={busy || !input.trim()}>Send</button>
      </form>
    </div>
  );
}
