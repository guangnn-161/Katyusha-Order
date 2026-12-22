import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { api } from "./api";

export interface SessionState {
  ok: boolean;
  state: string;
  remaining: number;
  remaining_human: string;
  status: string;
  user_id?: string;
  display_name?: string;
  generation?: string;
}

interface SessionCtx {
  s: SessionState;
  loading: boolean;
  loginOpen: boolean;
  openLogin: () => void;
  closeLogin: () => void;
  refresh: () => Promise<boolean>;
}

type StatusResponse = Partial<SessionState> & { renew_required?: boolean };
type Profile = { user_id?: string; display_name?: string; generation?: string };
const SESSION_HINT_KEY = "ace2:brain-session-present";
const EMPTY: SessionState = { ok: false, state: "loading", remaining: 0, remaining_human: "", status: "" };
const SIGNED_OUT: SessionState = { ...EMPTY, state: "none" };
const Ctx = createContext<SessionCtx | null>(null);

function readHint() {
  try { return localStorage.getItem(SESSION_HINT_KEY) === "1"; }
  catch { return false; }
}

function writeHint(value: boolean) {
  try {
    if (value) localStorage.setItem(SESSION_HINT_KEY, "1");
    else localStorage.removeItem(SESSION_HINT_KEY);
  } catch { /* A hint is optional and never grants access. */ }
}

export function SessionProvider({ children }: { children: ReactNode }) {
  const [s, setS] = useState<SessionState>(() => readHint() ? EMPTY : SIGNED_OUT);
  const [loading, setLoading] = useState(() => readHint());
  const [loginOpen, setLoginOpen] = useState(false);
  const expiryWarned = useRef(false);
  const sequence = useRef(0);
  const pending = useRef<Promise<boolean> | null>(null);
  const synced = useRef(new Set<string>());

  const inspect = useCallback((supersede = false) => {
    if (!supersede && pending.current) return pending.current;
    const revision = ++sequence.current;
    const run = async () => {
      const result = await api.getTimed<StatusResponse>("/session/status", 12000);
      if (sequence.current !== revision) return false;
      if (result.error || typeof result.ok !== "boolean") {
        setS(previous => previous.ok ? previous : { ...EMPTY, state: "unknown" });
        setLoading(false);
        return false;
      }

      const verified = result.ok && result.state === "valid";
      let identity: Profile = result;
      if (verified && !result.user_id) {
        identity = await api.getTimed<Profile>("/session/profile", 16000);
        if (sequence.current !== revision) return false;
      }
      const sameGeneration = !result.generation || !identity.generation || result.generation === identity.generation;
      const account = verified && sameGeneration ? identity.user_id?.trim() : undefined;
      const ok = !!account;
      const state = ok ? "valid" : verified ? "unknown" : result.state ?? "none";
      if (ok || state === "unknown") writeHint(true);
      else if (["none", "expired", "signed_out"].includes(state)) writeHint(false);

      setS({
        ok, state, remaining: result.remaining ?? 0, remaining_human: result.remaining_human ?? "",
        status: result.status ?? "", user_id: account, display_name: ok ? identity.display_name : undefined,
        generation: ok ? result.generation : undefined,
      });
      setLoading(false);
      if (!ok) {
        expiryWarned.current = false;
        setLoginOpen(false);
      } else if (result.renew_required && !expiryWarned.current) {
        expiryWarned.current = true;
        setLoginOpen(true);
      } else if (!result.renew_required && expiryWarned.current) {
        expiryWarned.current = false;
        setLoginOpen(false);
      }
      return ok;
    };
    const request = run().finally(() => { if (pending.current === request) pending.current = null; });
    pending.current = request;
    return request;
  }, []);

  const refresh = useCallback(() => inspect(true), [inspect]);

  useEffect(() => {
    void inspect();
    const timer = window.setInterval(() => void inspect(), 30000);
    return () => {
      sequence.current++;
      pending.current = null;
      window.clearInterval(timer);
    };
  }, [inspect]);

  useEffect(() => {
    if (s.state !== "unknown") return;
    const timer = window.setInterval(() => void inspect(), 1000);
    return () => window.clearInterval(timer);
  }, [inspect, s.state]);

  useEffect(() => {
    const lock = () => {
      setS({ ...EMPTY, state: "unknown" });
      setLoginOpen(false);
      void refresh();
    };
    window.addEventListener("ace-session-required", lock);
    return () => window.removeEventListener("ace-session-required", lock);
  }, [refresh]);

  useEffect(() => {
    if (!s.ok || !s.user_id) return;
    const now = new Date();
    const quarter = `${now.getFullYear()}-Q${Math.floor(now.getMonth() / 3) + 1}`;
    const key = `ace2:account-sync:${s.user_id}:${now.toISOString().slice(0, 10)}`;
    if (synced.current.has(key)) return;
    synced.current.add(key);
    try {
      if (localStorage.getItem(key)) return;
      localStorage.setItem(key, "started");
    } catch { /* Allow the current session's metrics refresh with storage disabled. */ }
    void api.post("/account-research/sync", { quarter, include_submitted_regular: false }).then(result => {
      if (!result.error) return;
      try { localStorage.removeItem(key); } catch { /* Optional cache. */ }
    });
  }, [s.ok, s.user_id]);

  return <Ctx.Provider value={{
    s, loading, loginOpen, refresh,
    openLogin: () => setLoginOpen(true),
    closeLogin: () => setLoginOpen(false),
  }}>{children}</Ctx.Provider>;
}

export function useSession(): SessionCtx {
  const value = useContext(Ctx);
  if (!value) throw new Error("useSession must be used within a SessionProvider");
  return value;
}
