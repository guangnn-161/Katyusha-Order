import { useSyncExternalStore } from "react";
import {
  getTerminalPreferences,
  setTerminalPreference,
  subscribeTerminalPreferences,
} from "./terminalPreferences.mjs";

export const THEMES = [
  { id: "dark", label: "Bloomberg Dark" },
  { id: "light", label: "High-Contrast Light Terminal" },
] as const;

function setTheme(next: string) {
  if (next === "dark" || next === "light") setTerminalPreference("theme", next);
}

export function useTheme() {
  const { theme } = useSyncExternalStore(subscribeTerminalPreferences, getTerminalPreferences);
  return {
    theme,
    setTheme,
    toggle: () => setTheme(getTerminalPreferences().theme === "dark" ? "light" : "dark"),
  };
}
