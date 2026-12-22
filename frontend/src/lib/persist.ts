import { createContext, useContext, useEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";

export const TemporaryWorkspace = createContext(false);
export const WorkspacePersistence = createContext<{ account: string; legacyOwner?: string } | null>(null);

export function useWorkspaceStorage() {
  const scope = useContext(WorkspacePersistence);
  const key = (name: string) => scope && /^(sim:|forge:|tpl:|catalog:job$)/.test(name)
    ? `ace2:workspace:${encodeURIComponent(scope.account)}:${name}` : `ace2:${name}`;
  const read = (name: string) => {
    const scoped = key(name);
    return localStorage.getItem(scoped) ??
      (scoped !== `ace2:${name}` && scope?.account === scope?.legacyOwner
        ? localStorage.getItem(`ace2:${name}`) : null);
  };
  return { key, read };
}

// Drop-in replacement for useState that mirrors the value to localStorage, so a screen's
// working state (simulation config, template text, generated expressions, super-alpha setup…)
// survives navigation AND a full page reload. State only changes when the user changes it or
// a fresh generation replaces it — never on mount/return. Namespaced under ace2- keys.
export function usePersistentState<T>(key: string, initial: T): [T, Dispatch<SetStateAction<T>>] {
  const temporary = useContext(TemporaryWorkspace);
  const workspace = useWorkspaceStorage();
  const storageKey = workspace.key(key);
  const [value, setValue] = useState<T>(() => {
    if (temporary) return initial;
    try {
      const raw = workspace.read(key);
      return raw !== null ? (JSON.parse(raw) as T) : initial;
    } catch {
      return initial;
    }
  });

  // Persist on every change. Guard the first run so we don't rewrite the same value we just read.
  const first = useRef(true);
  useEffect(() => {
    if (temporary) return;
    if (first.current) { first.current = false; return; }
    try { localStorage.setItem(storageKey, JSON.stringify(value)); } catch {}
  }, [storageKey, value, temporary]);

  return [value, setValue];
}
