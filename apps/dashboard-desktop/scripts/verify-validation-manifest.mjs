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

function readSurface(label, reportPath) {
  const markdown = readFileSync(reportPath, { encoding: "utf-8" });
  return {
    label,
    report: reportPath.split("/").pop() ?? "",
    overall_status: extractOverallStatus(markdown),
    first_failing_section: extractFirstFailingSection(markdown),
  };
}

const desktopReportPath = readRequiredEnv("PERDURA_DESKTOP_REPORT_PATH");
const androidReportPath = readRequiredEnv("PERDURA_ANDROID_REPORT_PATH");
const indexPath = readRequiredEnv("PERDURA_VALIDATION_INDEX_PATH");
const manifestPath = readRequiredEnv("PERDURA_VALIDATION_MANIFEST_PATH");

requireFile(desktopReportPath, "desktop report");
requireFile(androidReportPath, "android report");
requireFile(indexPath, "validation index");
requireFile(manifestPath, "validation manifest");

const manifest = JSON.parse(readFileSync(manifestPath, { encoding: "utf-8" }));

if (manifest.kind !== "dashboard_validation_bundle") {
  console.error(`Unexpected manifest kind: ${String(manifest.kind)}`);
  process.exit(1);
}

if (manifest.index !== "index.md") {
  console.error(`Unexpected manifest index field: ${String(manifest.index)}`);
  process.exit(1);
}

if (!Array.isArray(manifest.surfaces) || manifest.surfaces.length !== 2) {
  console.error("Manifest surfaces must contain exactly desktop and android entries");
  process.exit(1);
}

const expectedSurfaces = [
  readSurface("desktop", desktopReportPath),
  readSurface("android", androidReportPath),
];

for (const expectedSurface of expectedSurfaces) {
  const actualSurface = manifest.surfaces.find((surface) => surface?.label === expectedSurface.label);
  if (!actualSurface) {
    console.error(`Manifest missing surface entry: ${expectedSurface.label}`);
    process.exit(1);
  }
  if (actualSurface.report !== expectedSurface.report) {
    console.error(`Manifest report mismatch for ${expectedSurface.label}: ${String(actualSurface.report)} != ${expectedSurface.report}`);
    process.exit(1);
  }
  if (actualSurface.overall_status !== expectedSurface.overall_status) {
    console.error(`Manifest overall_status mismatch for ${expectedSurface.label}: ${String(actualSurface.overall_status)} != ${expectedSurface.overall_status}`);
    process.exit(1);
  }
  if ((actualSurface.first_failing_section ?? null) !== expectedSurface.first_failing_section) {
    console.error(`Manifest first_failing_section mismatch for ${expectedSurface.label}: ${String(actualSurface.first_failing_section)} != ${String(expectedSurface.first_failing_section)}`);
    process.exit(1);
  }
}

console.log(`Verified validation manifest: ${manifestPath}`);
