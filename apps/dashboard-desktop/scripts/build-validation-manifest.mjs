import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { basename, dirname, resolve } from "node:path";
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

function extractOverallStatus(markdown) {
  const match = markdown.match(/^Overall status: (PASS|FAIL)$/m);
  return match?.[1] ?? "UNKNOWN";
}

function extractFirstFailingSection(markdown) {
  const sections = markdown.split(/^## /m).slice(1);
  for (const section of sections) {
    const titleLine = section.split("\n", 1)[0]?.trim();
    const statusMatch = section.match(/^- status: FAIL \(exit \d+\)$/m);
    if (titleLine && statusMatch) {
      return titleLine;
    }
  }
  return null;
}

function buildEntry(label, reportPath) {
  const markdown = readFileSync(reportPath, { encoding: "utf-8" });
  return {
    label,
    report: basename(reportPath),
    overall_status: extractOverallStatus(markdown),
    first_failing_section: extractFirstFailingSection(markdown),
  };
}

const desktopReportPath = readRequiredEnv("PERDURA_DESKTOP_REPORT_PATH");
const androidReportPath = readRequiredEnv("PERDURA_ANDROID_REPORT_PATH");
const indexPath = readRequiredEnv("PERDURA_VALIDATION_INDEX_PATH");
const manifestPath = readRequiredEnv("PERDURA_VALIDATION_MANIFEST_PATH");

const manifest = {
  kind: "dashboard_validation_bundle",
  generated_from: basename(dirname(indexPath)),
  surfaces: [
    buildEntry("desktop", desktopReportPath),
    buildEntry("android", androidReportPath),
  ],
  index: basename(indexPath),
};

mkdirSync(dirname(manifestPath), { recursive: true });
writeFileSync(manifestPath, `${JSON.stringify(manifest, null, 2)}\n`, {
  encoding: "utf-8",
});
console.log(`Wrote validation manifest: ${manifestPath}`);
