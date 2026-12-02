// Thin API client. Session lives in an HttpOnly cookie; every request sends the
// CSRF header the backend requires for state-changing calls.

export class ApiError extends Error {
  status: number;
  detail: any;
  constructor(status: number, detail: any) {
    super(typeof detail === "string" ? detail : detail?.message || JSON.stringify(detail));
    this.status = status;
    this.detail = detail;
  }
}

export async function api<T = any>(path: string, opts: { method?: string; body?: any } = {}): Promise<T> {
  const res = await fetch(path, {
    method: opts.method || "GET",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Requested-With": "goat" },
    body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    cache: "no-store",
  });
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) {
    if (res.status === 401 && typeof window !== "undefined" && !path.startsWith("/api/auth/")) {
      window.location.href = "/login";
    }
    throw new ApiError(res.status, data?.detail ?? data);
  }
  return data as T;
}

export const post = <T = any>(path: string, body?: any) => api<T>(path, { method: "POST", body: body ?? {} });
export const put = <T = any>(path: string, body?: any) => api<T>(path, { method: "PUT", body });
export const del = <T = any>(path: string) => api<T>(path, { method: "DELETE" });

export function errMsg(e: unknown): string {
  if (e instanceof ApiError) {
    const d = e.detail;
    if (d?.violations) return d.violations.map((v: any) => v.message).join("; ");
    if (d?.problems) return d.problems.join("; ");
    if (Array.isArray(d)) return d.map((x: any) => x.msg).join("; ");
    return d?.message || (typeof d === "string" ? d : e.message);
  }
  return (e as Error)?.message || String(e);
}
