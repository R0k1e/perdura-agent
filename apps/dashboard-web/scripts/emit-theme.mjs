import { writeFile, mkdir, readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { dashboardOutputDir } from "./dashboard-output.mjs";
import { inlineStylesheet } from "./inline-stylesheet.mjs";
import { checkThemeProperties, emitPluginUi } from "./plugin-ui-assets.mjs";

const styles = resolve(import.meta.dirname, "../src/styles");
const license = await readFile(resolve(styles, "../vendor/web-awesome/LICENSE.md"), "utf8");
const header = `/* Generated from src/styles/plugin-index.css.\n\nWeb Awesome 3.15.0\n${license}*/\n`;

const theme = inlineStylesheet(resolve(styles, "plugin-index.css"));
checkThemeProperties(theme, "theme.css");
await mkdir(dashboardOutputDir, { recursive: true });
const destination = resolve(dashboardOutputDir, "theme.css");
await writeFile(destination, header + theme, "utf8");
console.log(`emitted ${destination}`);
await emitPluginUi(await readFile(resolve(styles, "tokens.css"), "utf8"));
