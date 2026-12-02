"use client";
import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { api, errMsg, post } from "@/lib/api";

export default function Login() {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [totp, setTotp] = useState("");
  const [needTotp, setNeedTotp] = useState(false);
  const [registering, setRegistering] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => { api("/api/auth/status").then((s) => setRegistering(s.registration_open)).catch(() => {}); }, []);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true); setErr(null);
    try {
      await post(registering ? "/api/auth/register" : "/api/auth/login", { email, password, totp_code: totp || undefined });
      router.replace("/");
    } catch (e: any) {
      if (e?.detail === "TOTP_REQUIRED") setNeedTotp(true);
      else setErr(errMsg(e));
    } finally { setBusy(false); }
  };

  return (
    <div className="min-h-screen grid place-items-center p-4">
      <form onSubmit={submit} className="panel w-full max-w-sm p-6 space-y-4">
        <div className="text-center">
          <div className="mx-auto w-12 h-12 rounded-xl bg-gradient-to-br from-emerald-400 to-emerald-700 grid place-items-center text-black text-2xl font-black shadow-[0_0_30px_rgba(16,245,160,0.4)]">G</div>
          <h1 className="mt-3 text-2xl font-extrabold">GOAT <span className="text-bull">TRADE AI</span></h1>
          <p className="text-xs text-dim mt-1">{registering ? "Create the owner account (single-owner platform)" : "Secure sign-in"}</p>
        </div>
        <input className="input" type="email" placeholder="Email" autoComplete="username" value={email} onChange={(e) => setEmail(e.target.value)} required />
        <input className="input" type="password" placeholder={registering ? "Password (12+ characters)" : "Password"} autoComplete={registering ? "new-password" : "current-password"}
          value={password} onChange={(e) => setPassword(e.target.value)} required minLength={12} />
        {needTotp && <input className="input num" inputMode="numeric" placeholder="2FA code" value={totp} onChange={(e) => setTotp(e.target.value)} autoFocus />}
        {err && <div className="text-bear text-sm">{err}</div>}
        <button className="btn btn-primary w-full" disabled={busy}>{busy ? "…" : registering ? "Create account" : "Sign in"}</button>
        <p className="text-[11px] text-dim text-center">Starts in paper-trading mode with simulated data. Live trading requires 2FA and separate activation.</p>
      </form>
    </div>
  );
}
