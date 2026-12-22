export const TERMINAL_COLORS = Object.freeze({
  dark: Object.freeze({
    "--bg": "#0D1520",
    "--bg-2": "#101C29",
    "--surface": "#142332",
    "--surface-2": "#1A2D3E",
    "--faint": "#233649",
    "--fg": "#F0F6FA",
    "--mut": "#B3C5D3",
    "--mut-2": "#A5BACA",
    "--acc": "#6DE2C0",
    "--acc-2": "#8EEDD0",
    "--acc-fg": "#092620",
    "--acc-weak": "#193A36",
    "--acc-line": "#6DE2C0",
    "--ok": "#7DDEA6",
    "--warn": "#F7CC7B",
    "--bad": "#FFABAC",
    "--info": "#A9CCFF",
    "--bad-fg": "#1C0D12",
    "--ok-weak": "#1B352B",
    "--warn-weak": "#392E1B",
    "--bad-weak": "#3F272E",
    "--info-weak": "#193548",
    "--line": "#748FA8",
    "--line-2": "#89A2B8",
    "--focus": "#A9CCFF",
    "--focus-on-fill": "#092620",
    "--scroll-thumb": "#89A2B8",
    "--scroll-thumb-hover": "#B3C5D3",
    "--scroll-track": "#172838",
  }),
  light: Object.freeze({
    "--bg": "#F2F6F8",
    "--bg-2": "#EAF1F4",
    "--surface": "#FFFFFF",
    "--surface-2": "#E9F1F4",
    "--faint": "#DFEAEE",
    "--fg": "#102334",
    "--mut": "#435968",
    "--mut-2": "#506678",
    "--acc": "#006454",
    "--acc-2": "#005245",
    "--acc-fg": "#FFFFFF",
    "--acc-weak": "#DCEFE8",
    "--acc-line": "#006454",
    "--ok": "#14623B",
    "--warn": "#785000",
    "--bad": "#962D3B",
    "--info": "#2459A8",
    "--bad-fg": "#FFFFFF",
    "--ok-weak": "#DFEFE5",
    "--warn-weak": "#F7EDDB",
    "--bad-weak": "#F7E5E8",
    "--info-weak": "#E4EDF9",
    "--line": "#5C7284",
    "--line-2": "#526879",
    "--focus": "#2459A8",
    "--focus-on-fill": "#FFFFFF",
    "--scroll-thumb": "#5C7284",
    "--scroll-thumb-hover": "#435968",
    "--scroll-track": "#DFEAEE",
  }),
});

const neutralAndTintBackdrops = [
  "--bg", "--bg-2", "--surface", "--surface-2", "--faint", "--acc-weak",
  "--ok-weak", "--warn-weak", "--bad-weak", "--info-weak",
];
const primaryActionFills = ["--acc", "--acc-2"];

const groups = [
  ["T1", "text", ["--fg", "--mut", "--mut-2", "--acc", "--acc-2", "--ok", "--warn", "--bad", "--info"], neutralAndTintBackdrops],
  ["T2", "text", ["--acc-fg"], primaryActionFills],
  ["T3", "text", ["--bad-fg"], ["--bad"]],
  ["U1", "non-text", ["--line", "--line-2", "--acc-line", "--focus", "--acc", "--acc-2", "--bad"], neutralAndTintBackdrops],
  ["U2", "non-text", ["--focus-on-fill"], [...primaryActionFills, "--bad"]],
  ["U3", "non-text", ["--scroll-thumb", "--scroll-thumb-hover"], ["--scroll-track"]],
  ["U4", "non-text", ["--ok", "--warn", "--info"], neutralAndTintBackdrops],
];

/**
 * @typedef {Readonly<{
 *   groupId: "T1" | "T2" | "T3" | "U1" | "U2" | "U3" | "U4",
 *   kind: "text" | "non-text",
 *   foregroundToken: string,
 *   backgroundToken: string,
 *   minimumRatio: 4.5 | 3
 * }>} ContrastPairSpec
 */

/** @type {readonly ContrastPairSpec[]} */
export const CONTRAST_PAIRS = Object.freeze(groups.flatMap(([groupId, kind, foregrounds, backgrounds]) =>
  foregrounds.flatMap((foregroundToken) => backgrounds.map((backgroundToken) => Object.freeze({
    groupId,
    kind,
    foregroundToken,
    backgroundToken,
    minimumRatio: kind === "text" ? 4.5 : 3,
  }))),
));

const pairKey = ({ groupId, foregroundToken, backgroundToken }) =>
  `${groupId} ${foregroundToken} / ${backgroundToken}`;
const declaredPairs = new Map(CONTRAST_PAIRS.map((pair) => [pairKey(pair), pair]));

export function validateContrastPairs(pairs) {
  const seen = new Set();
  for (const pair of pairs) {
    if (!pair || typeof pair !== "object") throw new Error("Invalid contrast pair");
    const key = pairKey(pair);
    const declared = declaredPairs.get(key);
    if (!declared || pair.kind !== declared.kind || pair.minimumRatio !== declared.minimumRatio) {
      throw new Error(`Invalid or undeclared contrast pair: ${key}`);
    }
    if (seen.has(key)) throw new Error(`Duplicate contrast pair: ${key}`);
    seen.add(key);
  }
  for (const key of declaredPairs.keys()) {
    if (!seen.has(key)) throw new Error(`Missing contrast pair: ${key}`);
  }
}

const opaqueHex = /^#[\da-f]{6}$/i;

function linearChannel(hexChannel) {
  const channel = Number.parseInt(hexChannel, 16) / 255;
  return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
}

export function relativeLuminance(hex) {
  if (typeof hex !== "string" || !opaqueHex.test(hex)) {
    throw new TypeError(`Expected an opaque #RRGGBB color, received ${hex}`);
  }
  return 0.2126 * linearChannel(hex.slice(1, 3))
    + 0.7152 * linearChannel(hex.slice(3, 5))
    + 0.0722 * linearChannel(hex.slice(5, 7));
}

export function contrastRatio(foreground, background) {
  const first = relativeLuminance(foreground);
  const second = relativeLuminance(background);
  return (Math.max(first, second) + 0.05) / (Math.min(first, second) + 0.05);
}

/** Evaluate opaque colors returned by getComputedStyle in the browser. */
export function computedContrastRatio(foreground, background) {
  function rgbHex(color) {
    const channels = /^rgb\((\d{1,3}),\s*(\d{1,3}),\s*(\d{1,3})\)$/i.exec(color)?.slice(1).map(Number);
    if (!channels || channels.some(channel => channel > 255)) {
      throw new TypeError(`Expected an opaque computed RGB color, received ${color}`);
    }
    return '#' + channels.map(channel => channel.toString(16).padStart(2, '0')).join('');
  }
  return contrastRatio(rgbHex(foreground), rgbHex(background));
}

export function auditTerminalContrast(palettes = TERMINAL_COLORS, pairs = CONTRAST_PAIRS) {
  validateContrastPairs(pairs);
  return Object.keys(TERMINAL_COLORS).map((theme) => {
    const palette = palettes[theme];
    const minima = { text: Infinity, "non-text": Infinity };
    const failures = [];

    for (const pair of pairs) {
      const ratio = contrastRatio(palette?.[pair.foregroundToken], palette?.[pair.backgroundToken]);
      minima[pair.kind] = Math.min(minima[pair.kind], ratio);
      if (ratio < pair.minimumRatio) failures.push({ pair, ratio });
    }
    return { theme, checks: pairs.length, minima, failures };
  });
}
