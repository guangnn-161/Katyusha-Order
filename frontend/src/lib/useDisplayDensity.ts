import { useSyncExternalStore } from "react";
import {
  getTerminalPreferences,
  setTerminalPreference,
  subscribeTerminalPreferences,
  type DisplayDensity,
} from "./terminalPreferences.mjs";

function setDensity(density: DisplayDensity) {
  setTerminalPreference("density", density);
}

export function useDisplayDensity() {
  const { density } = useSyncExternalStore(subscribeTerminalPreferences, getTerminalPreferences);
  return { density, setDensity };
}
