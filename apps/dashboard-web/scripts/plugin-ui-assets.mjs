import { createHash } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { dashboardOutputDir } from "./dashboard-output.mjs";
import { cssCustomProperties } from "./style-selector-utils.mjs";

const vendor = resolve(import.meta.dirname, "../vendor/plugin-ui");
const require = createRequire(import.meta.url);

export function checkThemeProperties(css, name) {
  const { definitions, references } = cssCustomProperties(css, name);
  const missing = [...references].filter((property) => !definitions.has(property)).sort();
  if (missing.length) {
    throw new Error(`${name} references undefined custom properties: ${missing.join(", ")}`);
  }
}

async function readPins(directory) {
  return JSON.parse(await readFile(resolve(directory, "source.json"), "utf-8"));
}

async function pinnedFile(directory, { name, sha256 }) {
  const bytes = await readFile(resolve(directory, name));
  if (createHash("sha256").update(bytes).digest("hex") !== sha256) {
    throw new Error(`Plugin UI vendor digest mismatch: ${name}`);
  }
  return bytes;
}

export async function emitPluginUi(tokens) {
  const output = resolve(dashboardOutputDir, "plugin-ui");
  await mkdir(output, { recursive: true });
  const pins = await readPins(vendor);
  for (const pin of pins.files.filter(({ name }) => /\.(css|js)$/.test(name))) {
    await writeFile(resolve(output, pin.name), await pinnedFile(vendor, pin));
  }
  const blocks = await readFile(resolve(import.meta.dirname, "../src/plugin-ui/blocks.js"));
  await writeFile(resolve(output, "blocks.js"), blocks);
  const mapping = await readFile(resolve(import.meta.dirname, "../src/plugin-ui/theme.css"), "utf-8");
  const accent = /^([ \t]*--accent:)\s*([^;]+);/m;
  if (!accent.test(tokens)) throw new Error("Dashboard theme does not declare an accent");
  const appTokens = tokens.replace(accent, "$1 var(--app-accent, $2);");
  const font = `@font-face {
  font-family: "Inter Variable";
  src: url("inter.woff2") format("woff2");
  font-weight: 100 900;
  font-display: swap;
}`;
  const theme = [appTokens, font, mapping].join("\n");
  checkThemeProperties(theme, "plugin-ui/theme.css");
  await writeFile(resolve(output, "theme.css"), theme);
  const defaults = await readFile(resolve(import.meta.dirname, "../src/plugin-ui/own-page.css"), "utf-8");
  const ownPageTheme = `@layer perdura-defaults {\n${tokens}\n${defaults}\n}\n`;
  checkThemeProperties(ownPageTheme, "plugin-ui/own-page.css");
  await writeFile(resolve(output, "own-page.css"), ownPageTheme);
  const inter = require.resolve("@fontsource-variable/inter/files/inter-latin-wght-normal.woff2");
  await writeFile(resolve(output, "inter.woff2"), await readFile(inter));
}

export async function pluginUiPackages(directory = vendor) {
  const pins = await readPins(directory);
  const files = new Map(await Promise.all(pins.files.map(async (pin) =>
    [pin.name, await pinnedFile(directory, pin)],
  )));
  const packages = pins.packages.flatMap(({ modules, ...entry }) => [entry, ...(modules ?? [])]);
  return packages.map(({ notices, ...entry }) => ({
    ...entry,
    ecosystem: "npm",
    files: notices.map((name) => ({ name, text: files.get(name).toString("utf-8") })),
  }));
}
