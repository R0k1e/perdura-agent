import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const tauriRoot = resolve(scriptDir, "..");

function readRequiredEnv(name) {
  const value = process.env[name]?.trim();
  if (!value) {
    console.error(`Missing required environment variable: ${name}`);
    process.exit(2);
  }
  return resolve(tauriRoot, value);
}

function requireFile(path, label) {
  if (!existsSync(path)) {
    console.error(`Missing required ${label}: ${path}`);
    process.exit(1);
  }
}

function ensurePattern(markdown, pattern, message) {
  if (!pattern.test(markdown)) {
    console.error(message);
    process.exit(1);
  }
}

const desktopReportPath = readRequiredEnv("PERDURA_DESKTOP_REPORT_PATH");
const androidReportPath = readRequiredEnv("PERDURA_ANDROID_REPORT_PATH");
const indexPath = readRequiredEnv("PERDURA_VALIDATION_INDEX_PATH");

requireFile(desktopReportPath, "desktop report");
requireFile(androidReportPath, "android report");
requireFile(indexPath, "validation index");

const desktopMarkdown = readFileSync(desktopReportPath, { encoding: "utf-8" });
const androidMarkdown = readFileSync(androidReportPath, { encoding: "utf-8" });
const indexMarkdown = readFileSync(indexPath, { encoding: "utf-8" });

ensurePattern(desktopMarkdown, /^# Desktop validation report$/m, "Desktop report missing title");
ensurePattern(desktopMarkdown, /^Overall status: (PASS|FAIL)$/m, "Desktop report missing overall status");
ensurePattern(androidMarkdown, /^# Android validation report$/m, "Android report missing title");
ensurePattern(androidMarkdown, /^Overall status: (PASS|FAIL)$/m, "Android report missing overall status");
ensurePattern(indexMarkdown, /^# Dashboard Tauri validation evidence index$/m, "Validation index missing title");
ensurePattern(indexMarkdown, /\| Surface \| Overall status \| First failing section \| Report \|/, "Validation index missing summary table header");
ensurePattern(indexMarkdown, /\| Desktop \| (PASS|FAIL|UNKNOWN) \| .* \| \[desktop\.md\]\(desktop\.md\) \|/, "Validation index missing desktop row");
ensurePattern(indexMarkdown, /\| Android \| (PASS|FAIL|UNKNOWN) \| .* \| \[android\.md\]\(android\.md\) \|/, "Validation index missing android row");

console.log(`Verified validation bundle: ${indexPath}`);
