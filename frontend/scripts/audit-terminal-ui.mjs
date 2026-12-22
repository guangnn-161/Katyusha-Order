import { readdir, readFile } from "node:fs/promises";
import { extname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import {
  auditTerminalContrast,
  CONTRAST_PAIRS,
  TERMINAL_COLORS as WORKSPACE_PALETTE,
} from "../src/styles/terminalContrast.mjs";

const frontend = fileURLToPath(new URL("../", import.meta.url));
const issues = [];

function stripCssComments(css) {
  return css.replace(/\/\*[\s\S]*?\*\//g, (comment) => comment.replace(/[^\r\n]/g, " "));
}

function* cssRules(css) {
  for (const rule of stripCssComments(css).matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const declarations = [...rule[2].matchAll(/(?:^|;)\s*([\w-]+)\s*:\s*([^;]*)(?=;|$)/g)]
      .map(([, property, value]) => [property, value.trim()]);
    if (declarations.length) {
      yield { selector: rule[1].trim(), declarations, index: rule.index + rule[1].search(/\S/) };
    }
  }
}

async function auditTokens() {
  const css = await readFile(join(frontend, "src/styles/tokens.css"), "utf8");
  const bySelector = new Map();
  const allowedSelectors = new Set([":root", ':root[data-theme="dark"]', ':root[data-theme="light"]']);
  const tokenNames = new Set(Object.keys(WORKSPACE_PALETTE.dark));
  for (const { selector, declarations } of cssRules(css)) {
    for (const part of selector.split(",").map((value) => value.trim())) {
      const tokens = bySelector.get(part) ?? new Map();
      for (const [property, value] of declarations) {
        if (tokenNames.has(property)) {
          if (!allowedSelectors.has(part)) issues.push("tokens.css: unexpected " + property + " scope " + part);
          if (tokens.has(property)) issues.push("tokens.css: duplicate " + property + " in " + part);
        }
        tokens.set(property, value);
      }
      bySelector.set(part, tokens);
    }
  }

  const palettes = {};
  for (const [theme, expected] of Object.entries(WORKSPACE_PALETTE)) {
    const root = bySelector.get(":root");
    const variant = bySelector.get(':root[data-theme="' + theme + '"]');
    const resolved = new Map([...(root ?? []), ...(variant ?? [])]);
    if (resolved.get("color-scheme") !== theme) {
      issues.push("tokens.css: " + theme + " must set color-scheme: " + theme);
    }
    const palette = {};
    for (const [token, hex] of Object.entries(expected)) {
      const value = resolved.get(token);
      if (value !== hex || (theme === "dark" && root?.get(token) !== hex)) {
        issues.push("tokens.css: " + theme + " " + token + " must resolve to " + hex + " from the active workspace palette");
      }
      palette[token] = value;
    }
    palettes[theme] = palette;
  }

  if (bySelector.get(":root")?.get("color-scheme") !== "dark") {
    issues.push("tokens.css: :root must default to color-scheme: dark");
  }
  if (issues.length) return;

  let checks = 0;
  let failures = 0;
  for (const result of auditTerminalContrast(palettes)) {
    checks += result.checks;
    failures += result.failures.length;
    for (const { pair, ratio } of result.failures) {
      issues.push(result.theme + " " + pair.groupId + " " + pair.foregroundToken + " / "
        + pair.backgroundToken + ": " + ratio.toFixed(4) + ":1 (requires " + pair.minimumRatio + ":1)");
    }
    console.log(result.theme + ": " + (result.checks - result.failures.length) + "/" + result.checks
      + " pairs passed (text min " + result.minima.text.toFixed(4)
      + ":1, non-text min " + result.minima["non-text"].toFixed(4) + ":1)");
  }
  console.log("Contrast: " + (checks - failures) + "/" + checks + " WCAG AA checks passed");
}

const paletteNames = new Set(Object.keys(WORKSPACE_PALETTE.dark));
const textPairs = new Set(CONTRAST_PAIRS.filter(({ kind }) => kind === "text")
  .map(({ foregroundToken, backgroundToken }) => foregroundToken + "/" + backgroundToken));
const nonTextPairs = new Set(CONTRAST_PAIRS.filter(({ kind }) => kind === "non-text")
  .map(({ foregroundToken, backgroundToken }) => foregroundToken + "/" + backgroundToken));
const outerSelector = /^(?:html|body|#root|\.(?:shell|shell-main|shell-content|route-workspace|terminal-page))(?![\w-])/i;
const rootSelector = /^(?:html|:root)\b(?![\w-])[^ >+~]*$/i;
const colorProperty = /^(?:color|background(?:-color|-image)?|(?:border|outline|text-decoration)(?:-[\w-]+)?|(?:caret|accent)-color|fill|stroke|scrollbar-color)$/;
const literalColor = /#[\da-f]{3,8}\b|\b(?:rgba?|hsla?|hwb|oklch|lab|color|color-mix)\s*\(/i;
const fontSize = /(?:^|[\s(,+*/-])((?:\d*\.)?\d+)(px|rem)\b/gi;

function tokenIn(value) {
  return /\bvar\(\s*(--[\w-]+)\s*\)/.exec(value ?? "")?.[1];
}

function auditDeclarations(selector, declarations, report) {
  const outer = selector.split(",").some((part) => outerSelector.test(part.trim()));
  const root = selector.split(",").some((part) => rootSelector.test(part.trim()));
  const values = new Map(declarations);
  const backdrop = tokenIn(values.get("background-color") ?? values.get("background"));
  const isOverlayBackdrop = /::backdrop$|^\.modal-overlay$/.test(selector);
  const isAsset = /(?:^|[ .])(?:logo|wordmark|brand-mark|research-background)(?:$|[ .:#-])/i.test(selector);

  for (const [property, raw] of declarations) {
    const value = raw.replace(/\s*!important\s*$/, "");
    if (property === "zoom" || /--ui-scale\b/.test(property + " " + value)) {
      report("app-driven scaling (" + property + ")");
    }
    if (root && (property === "font" || property === "font-size")) {
      report("browser root font size override");
    }
    if (property === "font" || property === "font-size") {
      for (const [, amount, unit] of value.matchAll(fontSize)) {
        if (Number(amount) < (unit.toLowerCase() === "px" ? 12 : 0.75)) report("sub-12px type (" + value + ")");
      }
    }
    if (outer && (
      (property === "overflow" && /^(?:hidden|clip)$/.test(value.split(/\s+/).slice(-1)[0])) ||
      (property === "overflow-y" && /^(?:hidden|clip)$/.test(value)) ||
      (property === "clip-path" && value !== "none")
    )) {
      report("outer scroll clipping (" + property + ": " + value + ")");
    }
    if (property === "text-overflow" && /^(?:ellipsis|clip)$/.test(value)) {
      report("text truncation requires a full-value control (" + selector + ")");
    }
    if (isAsset) continue;
    if (colorProperty.test(property) && !isOverlayBackdrop &&
      (literalColor.test(value) || /\b(?:repeating-)?(?:conic|linear|radial)-gradient\(/i.test(value))) {
      report("color outside the terminal tokens (" + property + ": " + value + ")");
    }
    if ((property === "filter" && /\b(?:brightness|opacity)\(/.test(value)) ||
      (property === "backdrop-filter" && value !== "none")) {
      report("color-changing filter (" + property + ")");
    }
    const foreground = tokenIn(value);
    const explicitInk = property === "color";
    const explicitMark = /^(?:outline(?:-color)?|border(?:-[\w-]+)?|fill|stroke)$/.test(property);
    // Solid actions can use the same token for fill and edge. The fill is their visible boundary.
    const visibleMark = explicitMark && (foreground !== backdrop || !property.startsWith("border"));
    if ((explicitInk || visibleMark) && paletteNames.has(foreground) && paletteNames.has(backdrop)) {
      const allowed = explicitInk ? textPairs : nonTextPairs;
      if (!allowed.has(foreground + "/" + backdrop)) {
        report("undeclared " + (explicitInk ? "text" : "non-text") + " pair " + foreground + " / " + backdrop);
      }
    }
  }
}

// Direct JSX style objects can contain nested expressions. Find each object's closing brace
// without counting braces inside string values.
function* jsxStyles(source) {
  for (const match of source.matchAll(/\bstyle\s*=\s*\{(?=\s*\{)/g)) {
    const start = match.index + match[0].length;
    let index = start;
    let depth = 1;
    let quote;
    for (; index < source.length && depth; index++) {
      const char = source[index];
      if (quote) {
        if (char === "\\") index++;
        else if (char === quote) quote = undefined;
      } else if (char === '"' || char === "'" || char === String.fromCharCode(96)) {
        quote = char;
      } else if (char === "{") depth++;
      else if (char === "}") depth--;
    }

    const tag = source.slice(source.lastIndexOf("<", match.index), match.index);
    const classes = /\bclassName\s*=\s*(?:\{\s*)?["']([^"']+)["']/.exec(tag)?.[1];
    const selector = [...(classes?.split(/\s+/).map((name) => "." + name) ?? []), /^<([\w-]+)/.exec(tag)?.[1]]
      .filter(Boolean).join(", ");
    const object = source.slice(start, index - 1);
    const declarations = [];
    for (const [, key, quoted, numeric] of object.matchAll(
      /(?:^|[{,])\s*["']?([\w-]+)["']?\s*:\s*(?:(["'](?:\\.|[^\\\r\n])*?["'])(?=\s*[,}]|\s*\?)|(-?(?:\d*\.)?\d+)\b)/g,
    )) {
      const property = key.replace(/[A-Z]/g, (letter) => "-" + letter.toLowerCase());
      const value = quoted?.slice(1, -1) ?? (property === "font-size" ? numeric + "px" : numeric);
      declarations.push([property, value]);
    }
    if (declarations.length) yield { selector, declarations, index: match.index };
  }
}

async function* sourceFiles(directory) {
  const entries = await readdir(directory, { withFileTypes: true });
  for (const entry of entries.sort((first, second) => first.name < second.name ? -1 : 1)) {
    const file = join(directory, entry.name);
    if (entry.isDirectory()) yield* sourceFiles(file);
    else if (/\.(?:css|[cm]?[jt]sx?)$/.test(entry.name) && !/\.d\.[cm]?ts$/.test(entry.name)) yield file;
  }
}

function reportAt(file, source, index, message) {
  const line = source.slice(0, index).split("\n").length;
  issues.push(relative(frontend, file) + ":" + line + ": " + message);
}

async function auditSource() {
  const indexFile = join(frontend, "index.html");
  const html = stripCssComments((await readFile(indexFile, "utf8")).replace(/<!--[\s\S]*?-->/g, ""));
  for (const [name, content] of [
    ["viewport", "width=device-width, initial-scale=1.0"],
    ["color-scheme", "dark light"],
    ["text-scale", "scale"],
  ]) {
    const tags = [...html.matchAll(/<meta\b[^>]*>/gi)]
      .filter(([tag]) => tag.includes('name="' + name + '"'));
    if (tags.length !== 1 || !tags[0][0].includes('content="' + content + '"')) {
      issues.push("index.html: expected " + name + " meta with content " + content);
    }
  }

  let count = 0;
  for await (const file of sourceFiles(join(frontend, "src"))) {
    const source = await readFile(file, "utf8");
    count++;
    const inspect = ({ selector, declarations, index }) => auditDeclarations(
      selector, declarations, (message) => reportAt(file, source, index, message),
    );
    if (extname(file) === ".css") {
      for (const rule of cssRules(source)) inspect(rule);
      continue;
    }

    const code = stripCssComments(source);
    for (const match of code.matchAll(
      /(?:\.style\s*\.\s*zoom\b|setProperty\(\s*["'](?:zoom|--ui-scale)["']|\buseAutoScale\s*\()/g,
    )) {
      reportAt(file, source, match.index, "app-driven scaling");
    }
    for (const style of jsxStyles(code)) inspect(style);

    const templateLiteral = new RegExp("\x60((?:\\\\[\\s\\S]|[^\x60\\\\])*)\x60", "g");
    for (const match of code.matchAll(templateLiteral)) {
      for (const rule of cssRules(match[1])) inspect({ ...rule, index: match.index + 1 + rule.index });
    }
  }
  console.log("Source audit: " + count + " source files and index.html checked");
}

const args = process.argv.slice(2);
if (args.some((arg) => arg !== "--tokens-only")) {
  console.error("Usage: node scripts/audit-terminal-ui.mjs [--tokens-only]");
  process.exitCode = 2;
} else {
  await auditTokens();
  if (!args.includes("--tokens-only")) await auditSource();
  if (issues.length) {
    for (const issue of [...new Set(issues)]) console.error(issue);
    console.error("Terminal UI audit failed with " + new Set(issues).size + " finding(s).");
    process.exitCode = 1;
  }
}
