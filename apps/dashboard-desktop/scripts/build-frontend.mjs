import { spawn } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import {
  nativeFrontendAssetBase,
  nativeFrontendAssetsDir,
  nativeFrontendDist,
} from "./native-frontend-paths.mjs";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const tauriRoot = resolve(scriptDir, "..");
const frontendRoot = resolve(tauriRoot, "../dashboard-web");

const env = {
  ...process.env,
  VITE_PERDURA_CLIENT_HOST: "desktop-app",
  VITE_PERDURA_DASHBOARD_OUTPUT_DIR: nativeFrontendDist,
  VITE_PERDURA_DASHBOARD_ASSET_BASE: nativeFrontendAssetBase,
  VITE_PERDURA_DASHBOARD_ASSETS_DIR: nativeFrontendAssetsDir,
};

const child = spawn("npm", ["run", "build"], {
  cwd: frontendRoot,
  env,
  stdio: "inherit",
});

child.on("exit", (code) => {
  process.exit(code ?? 1);
});
