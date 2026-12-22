export type TerminalTheme = "dark" | "light";
export type DisplayDensity = "standard" | "comfortable";

export interface UserDisplayPreferences {
  readonly theme: TerminalTheme;
  readonly density: DisplayDensity;
  readonly sidebarCollapsed: boolean;
  readonly slashShortcutEnabled: boolean;
}

type PreferenceStorage = Pick<Storage, "getItem" | "setItem">;
type PreferenceField = keyof UserDisplayPreferences;

export const DEFAULT_DISPLAY_PREFERENCES: UserDisplayPreferences;
export const DISPLAY_STORAGE_KEYS: {
  readonly theme: "ace2-theme";
  readonly density: "ace2:ui:density";
  readonly sidebarCollapsed: "ace2:ui:sidebar-collapsed";
  readonly slashShortcutEnabled: "ace2:ui:slash-shortcut-enabled";
};

export function readTerminalPreferences(storage?: PreferenceStorage | null): UserDisplayPreferences;
export function writeTerminalPreference<K extends PreferenceField>(
  storage: PreferenceStorage | null | undefined,
  field: K,
  value: UserDisplayPreferences[K],
): boolean;

export function initializeTerminalPreferences(root: HTMLElement, storage?: PreferenceStorage | null): void;
export function getTerminalPreferences(): UserDisplayPreferences;
export function subscribeTerminalPreferences(listener: () => void): () => void;
export function setTerminalPreference<K extends PreferenceField>(field: K, value: UserDisplayPreferences[K]): void;
export function terminalMotion(preference?: Pick<MediaQueryList, "matches">): "reduce" | "standard";
