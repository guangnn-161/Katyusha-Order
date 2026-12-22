// Tiny fetch wrapper. Every call goes to the same-origin /api (proxied to the backend in
// dev, served by FastAPI in prod). Errors always come back as { error } so the UI can
// humanise them rather than throwing raw responses at the user.

export type ApiResult<T> = T & { error?: string; httpStatus?: number };

async function request<T = any>(path: string, init?: RequestInit, timeoutMs = 0): Promise<ApiResult<T>> {
  let res: Response;
  let text: string;
  const requestId=crypto.randomUUID();
  const controller = timeoutMs > 0 && !init?.signal ? new AbortController() : null;
  const timeout = controller ? window.setTimeout(() => controller.abort(), timeoutMs) : null;
  window.dispatchEvent(new CustomEvent("ace-api-start",{detail:requestId}));
  try {
    res = await fetch(`/api${path}`, {
      headers: { "Content-Type": "application/json" },
      ...init,
      signal: init?.signal ?? controller?.signal,
    });
    text = await res.text();
  } catch (error) {
    return { error: error instanceof DOMException && error.name === "AbortError"
      ? "The request timed out. The backend job may still be running; check its saved experiment before starting another."
      : "network error — is the ACE Studio server running?" } as ApiResult<T>;
  } finally {
    if (timeout !== null) window.clearTimeout(timeout);
    window.dispatchEvent(new CustomEvent("ace-api-end",{detail:requestId}));
  }

  if (!text) return (res.ok ? {} : { error: `server error ${res.status}` }) as ApiResult<T>;
  try {
    const data = JSON.parse(text);
    if (!res.ok) {
      if (res.status === 401 && data?.code === "SESSION_REQUIRED" && !["/session/status", "/session/profile"].includes(path)) {
        window.dispatchEvent(new CustomEvent("ace-session-required"));
      }
      return { ...data, httpStatus: res.status, error: data.error || data.detail || `server error ${res.status}` } as ApiResult<T>;
    }
    return data as ApiResult<T>;
  } catch {
    return { error: `server error ${res.status}` } as ApiResult<T>;
  }
}

async function upload<T = any>(path: string, form: FormData): Promise<ApiResult<T>> {
  let res: Response;
  const requestId=crypto.randomUUID();
  window.dispatchEvent(new CustomEvent("ace-api-start",{detail:requestId}));
  try { res = await fetch(`/api${path}`, { method: "POST", body: form }); }
  catch { return { error: "network error — is the ACE Studio server running?" } as ApiResult<T>; }
  finally { window.dispatchEvent(new CustomEvent("ace-api-end",{detail:requestId})); }
  const text = await res.text();
  if (!text) return (res.ok ? {} : { error: `server error ${res.status}` }) as ApiResult<T>;
  try { const data=JSON.parse(text); if (!res.ok && res.status===401 && data?.code==="SESSION_REQUIRED") window.dispatchEvent(new CustomEvent("ace-session-required")); return (res.ok?data:{...data,error:data.error||data.detail||`server error ${res.status}`}) as ApiResult<T>; } catch { return { error: text.slice(0, 200) } as ApiResult<T>; }
}

export const api = {
  get: <T = any>(path: string) => request<T>(path),
  getTimed: <T = any>(path: string, timeoutMs: number) => request<T>(path, undefined, timeoutMs),
  post: <T = any>(path: string, body?: unknown) =>
    request<T>(path, { method: "POST", body: JSON.stringify(body ?? {}) }),
  postTimed: <T = any>(path: string, body: unknown, timeoutMs: number) =>
    request<T>(path, { method: "POST", body: JSON.stringify(body ?? {}) }, timeoutMs),
  put: <T = any>(path: string, body?: unknown) =>
    request<T>(path, { method: "PUT", body: JSON.stringify(body ?? {}) }),
  del: <T = any>(path: string) => request<T>(path, { method: "DELETE" }),
  upload,
};
