// Emit THIRD_PARTY_NOTICES.txt beside the built Dashboard. The Python Runtime
// package ships this build, its fonts (OFL-1.1) and its bundled npm code (MIT
// and others) included, so the notices travel with it. The desktop notice
// generator owns package discovery, license selection and rendering.
import { execFileSync } from "node:child_process";
import { readFile, writeFile, mkdir } from "node:fs/promises";
import { join, resolve } from "node:path";
import {
  NOTICES_FILE_NAME,
  PINNED_ROOT,
  npmProductionPackages,
  pinnedSpdxTexts,
  renderDashboardNotices,
  withStandardTexts,
} from "../../dashboard-desktop/scripts/third-party-notices.mjs";
import { dashboardOutputDir } from "./dashboard-output.mjs";
import { pluginUiPackages } from "./plugin-ui-assets.mjs";

const repoRoot = resolve(import.meta.dirname, "../../..");
const lockfile = JSON.parse(await readFile(join(repoRoot, "package-lock.json"), "utf-8"));
const version = execFileSync("uv", [
  "run", "--no-sync", "--no-python-downloads", "python",
  join(repoRoot, "apps/dashboard-desktop/scripts/desktop_release.py"), "print-version",
], { cwd: repoRoot, encoding: "utf-8" }).trim();
const spdx = await pinnedSpdxTexts(join(PINNED_ROOT, "spdx"));
const npmPackages = withStandardTexts(
  [...await npmProductionPackages({ repoRoot, lockfile, workspace: "apps/dashboard-web" }), ...await pluginUiPackages()],
  spdx,
);
await mkdir(dashboardOutputDir, { recursive: true });
const destination = resolve(dashboardOutputDir, NOTICES_FILE_NAME);
const utilitiesLicense = await readFile(resolve(import.meta.dirname, "../src/vendor/web-awesome/LICENSE.md"), "utf8");
const notices = renderDashboardNotices({ product: `Perdura Dashboard ${version}`, npmPackages });
await writeFile(destination, notices + "\nWeb Awesome 3.15.0 CSS utilities (MIT)\n\n" + utilitiesLicense, "utf-8");
console.log(`emitted ${destination}: ${npmPackages.length} npm packages`);
