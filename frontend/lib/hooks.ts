"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";

export function usePoll<T>(path: string | null, intervalMs = 10000, deps: any[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const load = useCallback(async () => {
    if (!path) return;
    setLoading(true);
    try {
      setData(await api<T>(path));
      setError(null);
    } catch (e: any) {
      setError(e?.message || "error");
    } finally {
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, ...deps]);
  useEffect(() => {
    load();
    if (!intervalMs) return;
    const t = setInterval(load, intervalMs);
    return () => clearInterval(t);
  }, [load, intervalMs]);
  return { data, error, loading, reload: load, setData };
}

type Handler = (event: string, data: any) => void;

/** Authenticated WebSocket (cookie auth). Auto-reconnects. */
export function useLiveEvents(onEvent: Handler) {
  const ref = useRef(onEvent);
  ref.current = onEvent;
  const [connected, setConnected] = useState(false);
  useEffect(() => {
    let ws: WebSocket | null = null;
    let stop = false;
    let retry: any;
    const connect = () => {
      const explicit = process.env.NEXT_PUBLIC_WS_URL;
      const url = explicit || `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`;
      ws = new WebSocket(url);
      ws.onopen = () => setConnected(true);
      ws.onmessage = (m) => {
        try {
          const { event, data } = JSON.parse(m.data);
          ref.current(event, data);
        } catch {}
      };
      ws.onclose = () => {
        setConnected(false);
        if (!stop) retry = setTimeout(connect, 3000);
      };
    };
    connect();
    return () => {
      stop = true;
      clearTimeout(retry);
      ws?.close();
    };
  }, []);
  return connected;
}
