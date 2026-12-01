import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const tauriRoot = resolve(scriptDir, "..");

function readMode() {
  const mode = process.argv[2]?.trim();
  if (mode === "desktop" || mode === "android") {
    return mode;
  }
  console.error("Usage: node ./scripts/check-toolchain.mjs <desktop|android>");
  process.exit(2);
}

function commandVersion(command, args = ["--version"]) {
  try {
    return execFileSync(command, args, {
      cwd: tauriRoot,
      encoding: "utf-8",
      stdio: ["ignore", "pipe", "pipe"],
    }).trim();
  } catch {
    return null;
  }
}

function checkCommand(rows, command, label, args = ["--version"]) {
  const version = commandVersion(command, args);
  rows.push({
    label,
    ok: version !== null,
    detail: version ?? `${command} not found`,
  });
}

async function runDesktopChecks() {
  const rows = [];
  checkCommand(rows, "cargo", "Rust cargo");
  checkCommand(rows, "rustc", "Rust compiler");
  checkCommand(rows, "npm", "npm");
  checkCommand(rows, "npm", "Tauri CLI", [
    "exec",
    "--offline",
    "--",
    "tauri",
    "--version",
  ]);
  checkCommand(rows, "uv", "uv (builds the bundled Runtime)");
  return rows;
}

async function runAndroidChecks() {
  const rows = [];
  checkCommand(rows, "cargo", "Rust cargo");
  checkCommand(rows, "rustc", "Rust compiler");
  checkCommand(rows, "npm", "npm");
  checkCommand(rows, "npm", "Tauri CLI", [
    "exec",
    "--offline",
    "--",
    "tauri",
    "--version",
  ]);
  checkCommand(rows, "java", "Java runtime", ["-version"]);
  checkCommand(rows, "adb", "Android adb", ["version"]);
  checkCommand(rows, "sdkmanager", "Android sdkmanager", ["--version"]);
  return rows;
}

function printRows(mode, rows) {
  console.log(`Toolchain check: ${mode}`);
  for (const row of rows) {
    const prefix = row.ok ? "OK " : "MISS";
    console.log(`${prefix}  ${row.label}: ${row.detail}`);
  }
}

const mode = readMode();
const rows = mode === "desktop" ? await runDesktopChecks() : await runAndroidChecks();
printRows(mode, rows);

if (rows.some((row) => !row.ok)) {
  process.exit(1);
}
