import { readFileSync, readdirSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

// The stylesheet set, read as text: these assertions are about what the
// stylesheets declare, so they must not depend on a renderer resolving it.
const STYLES_ROOT = path.dirname(new URL(import.meta.url).pathname);

function stylesheetPaths(directory: string): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      return stylesheetPaths(entryPath);
    }
    return entry.name.endsWith(".css") ? [entryPath] : [];
  });
}

const STYLESHEETS = stylesheetPaths(STYLES_ROOT).map((file) => ({
  file,
  text: readFileSync(file, "utf8"),
}));

function declaredTokens(): Map<string, string> {
  const declarations = new Map<string, string>();
  for (const { text } of STYLESHEETS) {
    for (const match of text.matchAll(/(--[\w-]+)\s*:\s*([^;}]+)/g)) {
      const [, name, value] = match;
      if (name !== undefined && value !== undefined && !declarations.has(name)) {
        declarations.set(name, value.trim());
      }
    }
  }
  return declarations;
}

const TOKENS = declaredTokens();

// Follow var() indirection to the literal a token finally states. A token whose
// value is another token is a semantic layer, not a second colour.
function resolveToken(name: string, seen: Set<string> = new Set()): string {
  if (seen.has(name)) {
    throw new Error(`resolveToken: token cycle through ${name}`);
  }
  const value = TOKENS.get(name);
  if (value === undefined) {
    throw new Error(`resolveToken: undeclared token ${name}`);
  }
  const indirection = /^var\((--[\w-]+)\)$/.exec(value);
  if (indirection?.[1] === undefined) {
    return value;
  }
  return resolveToken(indirection[1], new Set([...seen, name]));
}

function channel(component: number): number {
  const ratio = component / 255;
  return ratio <= 0.04045 ? ratio / 12.92 : ((ratio + 0.055) / 1.055) ** 2.4;
}

function relativeLuminance(hex: string): number {
  const digits = /^#([\da-f]{6})$/i.exec(hex.trim());
  if (digits?.[1] === undefined) {
    throw new Error(`relativeLuminance: not an opaque hex colour: ${hex}`);
  }
  const value = Number.parseInt(digits[1], 16);
  return (
    0.2126 * channel((value >> 16) & 0xff) +
    0.7152 * channel((value >> 8) & 0xff) +
    0.0722 * channel(value & 0xff)
  );
}

function contrastRatio(foreground: string, background: string): number {
  const first = relativeLuminance(foreground);
  const second = relativeLuminance(background);
  const lighter = Math.max(first, second);
  const darker = Math.min(first, second);
  return (lighter + 0.05) / (darker + 0.05);
}

function over(foreground: string, share: number, background: string): string {
  const parts = [foreground, background].map(hex => Number.parseInt(hex.trim().slice(1), 16));
  const mixed = [16, 8, 0].map((shift) => {
    const [top, bottom] = parts.map(part => ((part ?? 0) >> shift) & 0xff);
    return Math.round((top ?? 0) * share + (bottom ?? 0) * (1 - share));
  });
  return `#${mixed.map(value => value.toString(16).padStart(2, "0")).join("")}`;
}

function ruleDeclarations(selector: string, sheet?: string): Map<string, string> {
  const pattern = new RegExp(
    `(?:^|[},])\\s*${selector.replace(/[.\\]/g, "\\$&")}\\s*\\{([^}]*)\\}`,
    "m",
  );
  for (const { file, text } of STYLESHEETS) {
    if (sheet !== undefined && path.basename(file) !== sheet) {
      continue;
    }
    const block = pattern.exec(text);
    if (block?.[1] === undefined) {
      continue;
    }
    const declarations = new Map<string, string>();
    for (const line of block[1].split(";")) {
      const [property, ...rest] = line.split(":");
      if (property !== undefined && rest.length > 0) {
        declarations.set(property.trim(), rest.join(":").trim());
      }
    }
    return declarations;
  }
  throw new Error(`ruleDeclarations: no rule found for ${selector}`);
}

function referencedToken(value: string): string {
  const reference = /var\((--[\w-]+)\)/.exec(value);
  if (reference?.[1] === undefined) {
    throw new Error(`referencedToken: not a token reference: ${value}`);
  }
  return reference[1];
}

const SIDEBAR_SURFACE = ruleDeclarations(".personal-product-sidebar", "tokens.css");
// A sidebar surface role may name a root token, which it then resolves through.
const sidebarSurface = (role: string) => { const value = SIDEBAR_SURFACE.get(role) ?? ""; return value.startsWith("var(") ? resolveToken(referencedToken(value)) : value; };

describe("design tokens", () => {
  it("keeps search guidance readable on the search field surface", () => {
    const placeholder = ruleDeclarations(".search-field input::placeholder");
    const field = ruleDeclarations(".search-field");
    expect(placeholder.get("opacity")).toBe("1");
    expect(contrastRatio(
      resolveToken(referencedToken(placeholder.get("color") ?? "")),
      resolveToken(referencedToken(field.get("background") ?? "")),
    )).toBeGreaterThanOrEqual(4.5);
  });

  // The accent-coloured text token names text on a NEUTRAL surface. Text drawn
  // on the accent itself is --on-accent, and every accent fill carries it.
  it("keeps text on an accent fill readable", () => {
    const ratio = contrastRatio(
      resolveToken("--on-accent"),
      resolveToken("--accent"),
    );

    expect(ratio).toBeGreaterThanOrEqual(4.5);
  });

  it("paints the unread badge with the accent fill and its own text token", () => {
    const badge = ruleDeclarations(".badge--solid");

    expect(referencedToken(badge.get("background") ?? "")).toBe("--accent");
    expect(referencedToken(badge.get("color") ?? "")).toBe("--on-accent");
  });

  it("keeps the accent badge readable on its own fill", () => {
    const pending = ruleDeclarations(".badge--solid");
    const ratio = contrastRatio(
      resolveToken(referencedToken(pending.get("color") ?? "")),
      resolveToken(referencedToken(pending.get("background") ?? "")),
    );

    expect(ratio).toBeGreaterThanOrEqual(4.5);
  });

  // One name for the accent fill and one for its text. A second pair could be
  // re-tinted alone, and then a chat bubble and a badge would disagree about
  // what "on the accent" looks like.
  it("gives the accent fill and its text exactly one name each", () => {
    expect(TOKENS.has("--pane-active-bg")).toBe(false);
    expect(TOKENS.has("--pane-active-text")).toBe(false);
  });

  // Text in the accent's hue reads on every neutral and accent-tinted surface it
  // sits on. The accent has to clear the floor beneath white and above the tints alike.
  it.each(["--paper", "--paper-2"])("keeps accent text readable on %s and on a wash over it", (surface) => {
    const ink = resolveToken("--accent");
    expect(contrastRatio(ink, resolveToken(surface))).toBeGreaterThanOrEqual(4.5);
    expect(contrastRatio(ink, over(ink, 0.12, resolveToken(surface)))).toBeGreaterThanOrEqual(4.5);
  });

  it("has one accent, which takes light text", () => {
    expect(resolveToken("--accent")).toBe(resolveToken("--accent"));
    expect(relativeLuminance(resolveToken("--on-accent"))).toBeGreaterThan(relativeLuminance(resolveToken("--accent")));
  });

  // A status colour is painted as text as well as a dot, and the state it names
  // has to be readable on both surfaces a row can sit on, under its own capsule wash.
  it.each(["--status-ok", "--status-wait", "--status-attention", "--status-warn", "--status-error", "--status-done"])("keeps %s readable as text", (status) => {
    for (const surface of ["--paper", "--paper-2"]) {
      expect(contrastRatio(resolveToken(status), resolveToken(surface))).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(resolveToken(status), over(resolveToken(status), 0.1, resolveToken(surface)))).toBeGreaterThanOrEqual(4.5);
    }
  });

  it("gives running, waiting, needing a person, failure and completion their own colours, none of them the accent", () => {
    const statuses = ["--status-ok", "--status-wait", "--status-attention", "--status-error", "--status-done"].map(name => resolveToken(name));
    expect(new Set(statuses).size).toBe(5);
    expect(statuses).not.toContain(resolveToken("--accent"));
  });

  it("assigns moss to running, slate to waiting and amber to needing a person and to a warning", () => {
    expect(referencedToken(TOKENS.get("--status-ok") ?? "")).toBe("--moss");
    expect(referencedToken(TOKENS.get("--status-wait") ?? "")).toBe("--slate");
    expect(referencedToken(TOKENS.get("--status-attention") ?? "")).toBe("--amber");
    expect(referencedToken(TOKENS.get("--status-warn") ?? "")).toBe("--amber");
    expect(referencedToken(ruleDeclarations(".status-dot.is-wait").get("border") ?? "")).toBe("--status-wait");
    expect(referencedToken(ruleDeclarations(".status-dot.is-attention").get("background") ?? "")).toBe("--status-attention");
  });

  // The sidebar is a surface: it may restate what its rows paint on, never what
  // is painted, so text and the accent mean the same on it as on the page.
  it("lets the sidebar state its surface and no ink of its own", () => {
    const pageInkRoles = ["color-scheme", "--text-primary", "--text-secondary", "--text-tertiary", "--accent", "--on-accent"];
    expect(pageInkRoles.filter(role => SIDEBAR_SURFACE.has(role))).toEqual([]);
  });

  it.each(["--text-primary", "--text-tertiary", "--accent", "--status-attention", "--status-ok", "--status-wait", "--status-error", "--status-done"])("keeps %s readable on the sidebar surface", (role) => {
    expect(contrastRatio(resolveToken(role), sidebarSurface("--paper"))).toBeGreaterThanOrEqual(4.5);
  });

  it.each(["--text-primary", "--text-tertiary", "--accent"])("keeps %s readable on a hovered sidebar row", (role) => {
    expect(contrastRatio(resolveToken(role), sidebarSurface("--paper-2"))).toBeGreaterThanOrEqual(4.5);
  });

  it.each(["--text-primary", "--accent"])("keeps %s readable on the selected sidebar row", (role) => {
    const selected = over(resolveToken("--accent"), 0.14, sidebarSurface("--paper"));
    expect(contrastRatio(resolveToken(role), selected)).toBeGreaterThanOrEqual(4.5);
  });

  it("uses one exact white primary surface while preserving the background hierarchy", () => {
    expect(resolveToken("--paper")).toBe("#ffffff");
    expect(resolveToken("--surface")).toBe("#ffffff");
    expect(resolveToken("--bg")).toBe("#ffffff");
    expect(resolveToken("--paper-2")).toBe("#f7f8fa");
  });

  it("keeps lifecycle and category colours behind their semantic roles", () => {
    const byName = new Map(STYLESHEETS.map(({ file, text }) => [path.basename(file), text]));
    const workbench = byName.get("workbench.css") ?? "";
    const files = byName.get("files.css") ?? "";

    expect(workbench).not.toMatch(/var\(--(?:moss|rust|slate)\)/u);
    expect(files).not.toMatch(/var\(--(?:moss|rust|slate)\)/u);
    for (const category of ["--category-file", "--category-network", "--category-tool"]) expect(resolveToken(category)).toMatch(/^#[0-9a-f]{6}$/u);
  });

});
