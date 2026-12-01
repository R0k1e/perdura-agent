import { spawn } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const tauriRoot = resolve(scriptDir, "..");
const frontendRoot = resolve(tauriRoot, "../dashboard-web");

const env = {
  ...process.env,
  VITE_PERDURA_CLIENT_HOST: "mobile-app",
  TAURI_DEV_HOST: process.env.TAURI_DEV_HOST ?? "",
};

const child = spawn("npm", ["run", "dev", "--", "--port", "4174"], {
  cwd: frontendRoot,
  env,
  stdio: "inherit",
});

child.on("exit", (code) => {
  process.exit(code ?? 1);
});
