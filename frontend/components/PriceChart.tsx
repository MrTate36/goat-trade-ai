"use client";
import {
  CandlestickSeries,
  ColorType,
  createChart,
  HistogramSeries,
  IChartApi,
  IPriceLine,
  ISeriesApi,
  LineSeries,
  LineStyle,
  UTCTimestamp,
} from "lightweight-charts";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { px } from "@/lib/format";

export type Levels = { entry?: number; stop?: number; targets?: number[]; label?: string } | null;

const TFS = ["1m", "5m", "15m", "30m", "1h", "4h", "1d"];
const OVERLAYS = ["EMA20", "EMA50", "EMA200", "VWAP", "BB"] as const;

export default function PriceChart({ symbol, symbols, onSymbol, levels, liveQuote }: {
  symbol: string;
  symbols: string[];
  onSymbol: (s: string) => void;
  levels: Levels;
  liveQuote?: number;
}) {
  const box = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const candles = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const lines = useRef<Record<string, ISeriesApi<"Line">>>({});
  const vol = useRef<ISeriesApi<"Histogram"> | null>(null);
  const priceLines = useRef<IPriceLine[]>([]);
  const lastBar = useRef<any>(null);
  const [tf, setTf] = useState("1h");
  const [on, setOn] = useState<Record<string, boolean>>({ EMA20: true, EMA50: true, EMA200: false, VWAP: true, BB: false });
  const [meta, setMeta] = useState<{ source?: string; simulated?: boolean; rsi?: number; vol?: any; err?: string }>({});

  useEffect(() => {
    if (!box.current) return;
    const c = createChart(box.current, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: "#7fa596", fontSize: 11 },
      grid: { vertLines: { color: "rgba(20,40,31,0.45)" }, horzLines: { color: "rgba(20,40,31,0.45)" } },
      rightPriceScale: { borderColor: "#14281f" },
      timeScale: { borderColor: "#14281f", timeVisible: true },
      crosshair: { mode: 0 },
    });
    candles.current = c.addSeries(CandlestickSeries, {
      upColor: "#10b981", downColor: "#f43f5e", borderVisible: false, wickUpColor: "#10b981", wickDownColor: "#f43f5e",
    });
    vol.current = c.addSeries(HistogramSeries, { priceScaleId: "vol", priceFormat: { type: "volume" }, lastValueVisible: false });
    c.priceScale("vol").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    const mk = (color: string, style = LineStyle.Solid) =>
      c.addSeries(LineSeries, { color, lineWidth: 1, lineStyle: style, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
    lines.current = {
      ema20: mk("#34d399"), ema50: mk("#fbbf24"), ema200: mk("#a78bfa"), vwap: mk("#38bdf8", LineStyle.Dashed),
      bb_upper: mk("rgba(148,163,184,0.6)", LineStyle.Dotted), bb_lower: mk("rgba(148,163,184,0.6)", LineStyle.Dotted),
    };
    chart.current = c;
    return () => c.remove();
  }, []);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const d = await api<any>(`/api/market/bars?symbol=${encodeURIComponent(symbol)}&timeframe=${tf}&limit=300`);
        if (cancelled || !candles.current) return;
        const t = d.time as number[];
        const bars = t.map((time, i) => ({ time: time as UTCTimestamp, open: d.open[i], high: d.high[i], low: d.low[i], close: d.close[i] }));
        candles.current.setData(bars);
        lastBar.current = bars[bars.length - 1];
        vol.current?.setData(t.map((time, i) => ({
          time: time as UTCTimestamp, value: d.volume[i],
          color: d.close[i] >= d.open[i] ? "rgba(16,185,129,0.35)" : "rgba(244,63,94,0.35)",
        })));
        const series = (k: string) => t.map((time, i) => (d[k][i] == null ? { time: time as UTCTimestamp } : { time: time as UTCTimestamp, value: d[k][i] }));
        for (const k of Object.keys(lines.current)) lines.current[k].setData(series(k) as any);
        const rsi = d.rsi.filter((x: number | null) => x != null);
        setMeta({ source: d.source, simulated: d.simulated, rsi: rsi[rsi.length - 1], vol: d.volatility });
      } catch (e: any) {
        setMeta({ err: e.message });
      }
    };
    load();
    const id = setInterval(load, 30000);
    return () => { cancelled = true; clearInterval(id); };
  }, [symbol, tf]);

  // Live tick updates the last candle.
  useEffect(() => {
    if (!liveQuote || !lastBar.current || !candles.current) return;
    const b = lastBar.current;
    const nb = { ...b, close: liveQuote, high: Math.max(b.high, liveQuote), low: Math.min(b.low, liveQuote) };
    lastBar.current = nb;
    candles.current.update(nb);
  }, [liveQuote]);

  useEffect(() => {
    const vis = (k: string, v: boolean) => lines.current[k]?.applyOptions({ visible: v });
    vis("ema20", on.EMA20); vis("ema50", on.EMA50); vis("ema200", on.EMA200); vis("vwap", on.VWAP);
    vis("bb_upper", on.BB); vis("bb_lower", on.BB);
  }, [on]);

  // Entry zone, stop-loss and take-profit lines for the selected proposal/position.
  useEffect(() => {
    const s = candles.current;
    if (!s) return;
    priceLines.current.forEach((l) => s.removePriceLine(l));
    priceLines.current = [];
    if (!levels) return;
    const add = (price: number | undefined, color: string, title: string, style = LineStyle.Dashed) => {
      if (price) priceLines.current.push(s.createPriceLine({ price, color, lineWidth: 2, lineStyle: style, axisLabelVisible: true, title }));
    };
    add(levels.entry, "#e5e7eb", "ENTRY", LineStyle.Solid);
    add(levels.stop, "#f43f5e", "STOP");
    levels.targets?.forEach((t, i) => add(t, "#10f5a0", `TP${i + 1}`));
  }, [levels, symbol]);

  return (
    <div className="panel p-3 flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <select className="input !w-auto num font-semibold" value={symbol} onChange={(e) => onSymbol(e.target.value)}>
          {symbols.map((s) => <option key={s}>{s}</option>)}
        </select>
        <div className="flex rounded-lg border border-line overflow-hidden">
          {TFS.map((t) => (
            <button key={t} onClick={() => setTf(t)}
              className={`px-2.5 py-1 text-xs num ${t === tf ? "bg-bull text-black font-bold" : "text-dim hover:text-white"}`}>{t}</button>
          ))}
        </div>
        <div className="flex flex-wrap gap-1">
          {OVERLAYS.map((o) => (
            <button key={o} onClick={() => setOn({ ...on, [o]: !on[o] })}
              className={`chip ${on[o] ? "border-bull text-bull" : "text-dim"}`}>{o}</button>
          ))}
        </div>
        <div className="ml-auto flex items-center gap-2 text-xs">
          {meta.rsi != null && <span className="chip num">RSI {meta.rsi.toFixed(1)}</span>}
          {meta.vol?.shock && <span className="chip text-warn border-warn">VOL SHOCK {meta.vol.ratio}x</span>}
          {meta.simulated ? <span className="chip text-warn border-warn">SIMULATED DATA</span>
            : meta.source && <span className="chip text-bull">{meta.source}</span>}
        </div>
      </div>
      {levels && (
        <div className="text-xs text-dim num flex flex-wrap gap-3">
          <span className="text-white">{levels.label}</span>
          <span>Entry {px(levels.entry)}</span><span className="text-bear">Stop {px(levels.stop)}</span>
          {levels.targets?.map((t, i) => <span key={i} className="text-bull">TP{i + 1} {px(t)}</span>)}
        </div>
      )}
      {meta.err && <div className="text-bear text-xs">{meta.err}</div>}
      <div ref={box} className="h-[340px] sm:h-[430px] w-full" />
    </div>
  );
}
