export const DEFAULT_DISPLAY_PREFERENCES = Object.freeze({
  theme: "dark",
  density: "standard",
  sidebarCollapsed: false,
  slashShortcutEnabled: true,
});

export const DISPLAY_STORAGE_KEYS = Object.freeze({
  theme: "ace2-theme",
  density: "ace2:ui:density",
  sidebarCollapsed: "ace2:ui:sidebar-collapsed",
  slashShortcutEnabled: "ace2:ui:slash-shortcut-enabled",
});

const legacyLightThemes = new Set(["light-cool", "light-soft", "aurora-light"]);

function isValidPreference(field, value) {
  switch (field) {
    case "theme":
      return value === "dark" || value === "light";
    case "density":
      return value === "standard" || value === "comfortable";
    case "sidebarCollapsed":
    case "slashShortcutEnabled":
      return typeof value === "boolean";
    default:
      return false;
  }
}

export function writeTerminalPreference(storage, field, value) {
  if (!storage || !isValidPreference(field, value)) return false;
  try {
    storage.setItem(DISPLAY_STORAGE_KEYS[field], String(value));
    return true;
  } catch {
    return false;
  }
}

export function readTerminalPreferences(storage) {
  const preferences = { ...DEFAULT_DISPLAY_PREFERENCES };
  if (!storage) return Object.freeze(preferences);

  for (const field of Object.keys(DISPLAY_STORAGE_KEYS)) {
    try {
      const raw = storage.getItem(DISPLAY_STORAGE_KEYS[field]);
      if (field === "theme") {
        const theme = raw === "light" || legacyLightThemes.has(raw) ? "light" : "dark";
        preferences.theme = theme;
        if (raw !== theme) writeTerminalPreference(storage, field, theme);
        continue;
      }

      const value = typeof preferences[field] === "boolean" ? JSON.parse(raw) : raw;
      if (isValidPreference(field, value)) preferences[field] = value;
    } catch {
      // A blocked read or malformed JSON only affects this field.
    }
  }
  return Object.freeze(preferences);
}

let preferences = DEFAULT_DISPLAY_PREFERENCES;
let storage;
let root;
let motion;
const listeners = new Set();

export function terminalMotion(preference = motion) {
  return preference?.matches ? "reduce" : "standard";
}

function applyDisplayProfile() {
  if (!root) return;
  root.dataset.theme = preferences.theme;
  root.dataset.density = preferences.density;
  root.dataset.motion = terminalMotion();
}

function browserStorage() {
  try {
    return globalThis.localStorage;
  } catch {
    return undefined;
  }
}

export function initializeTerminalPreferences(documentRoot, displayStorage = browserStorage()) {
  if (!root) {
    storage = displayStorage;
    preferences = readTerminalPreferences(storage);
    motion = globalThis.matchMedia?.("(prefers-reduced-motion: reduce)");
    motion?.addEventListener?.("change", applyDisplayProfile);
  }
  root = documentRoot;
  applyDisplayProfile();
}

export function getTerminalPreferences() {
  return preferences;
}

export function subscribeTerminalPreferences(listener) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function setTerminalPreference(field, value) {
  if (!isValidPreference(field, value) || preferences[field] === value) return;
  preferences = Object.freeze({ ...preferences, [field]: value });
  applyDisplayProfile();
  writeTerminalPreference(storage, field, value);
  for (const listener of listeners) listener();
}
