import { spawn } from "node:child_process";
import { resolve } from "node:path";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const tauriRoot = resolve(scriptDir, "..");
const devRuntimePath = resolve(scriptDir, "dev-runtime.sh");

const tauriArgs = process.argv.slice(2);
if (tauriArgs.length === 0) {
  tauriArgs.push("dev");
}

const child = spawn(
  "npm",
  ["exec", "--offline", "--", "tauri", ...tauriArgs],
  {
    cwd: tauriRoot,
    env: {
      ...process.env,
      PERDURA_TAURI_HOST_SIDECAR: devRuntimePath,
    },
    stdio: "inherit",
  },
);

child.on("exit", (code, signal) => {
  if (signal !== null) {
    process.kill(process.pid, signal);
    return;
  }
  process.exit(code ?? 0);
});
