import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";

// Small route preferences only. Research rows remain in SQLite, never duplicated here.
export function useStoredState<T>(key: string, initial: T): [T, Dispatch<SetStateAction<T>>] {
  const [value, setValue] = useState<T>(() => {
    try { return JSON.parse(sessionStorage.getItem(key) || "null") ?? initial; }
    catch { return initial; }
  });
  const latest = useRef(value);
  const dirty = useRef(false);
  useEffect(() => {
    latest.current = value;
    dirty.current = true;
    const timer = window.setTimeout(flush, 250);
    return () => window.clearTimeout(timer);
  }, [value, key]);
  function flush() {
    if (!dirty.current) return;
    try { sessionStorage.setItem(key, JSON.stringify(latest.current)); dirty.current = false; } catch { /* optional */ }
  }
  useEffect(() => {
    const hide = () => { if (document.hidden) flush(); };
    window.addEventListener("pagehide", flush);
    document.addEventListener("visibilitychange", hide);
    return () => { flush(); window.removeEventListener("pagehide", flush); document.removeEventListener("visibilitychange", hide); };
  }, [key]);
  return [value, setValue];
}
