import { stat } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const tauriRoot = resolve(scriptDir, "..");

function readMode() {
  const mode = process.argv[2]?.trim();
  if (mode === "desktop" || mode === "android") {
    return mode;
  }
  console.error("Usage: node ./scripts/check-native-artifacts.mjs <desktop|android>");
  process.exit(2);
}

function readArtifactsFromEnv() {
  const configured = process.env.PERDURA_TAURI_EXPECTED_ARTIFACTS?.trim();
  if (!configured) {
    return [];
  }
  return configured
    .split(",")
    .map((value) => value.trim())
    .filter((value) => value.length > 0)
    .map((value) => resolve(tauriRoot, value));
}

async function fileInfo(path) {
  try {
    const entry = await stat(path);
    if (!entry.isFile()) {
      return {
        ok: false,
        detail: `${path} exists but is not a file`,
      };
    }
    if (entry.size <= 0) {
      return {
        ok: false,
        detail: `${path} is empty`,
      };
    }
    return {
      ok: true,
      detail: `${path} (${entry.size} bytes)`,
    };
  } catch {
    return {
      ok: false,
      detail: `${path} missing`,
    };
  }
}

async function collectDesktopRows() {
  const rows = [];
  const artifacts = readArtifactsFromEnv();
  if (artifacts.length === 0) {
    rows.push({
      label: "Desktop bundle artifacts",
      ok: false,
      detail:
        "No PERDURA_TAURI_EXPECTED_ARTIFACTS configured. Provide the built DMG path to audit.",
    });
    return rows;
  }
  for (const artifact of artifacts) {
    const info = await fileInfo(artifact);
    rows.push({
      label: "Desktop bundle artifact",
      ok: info.ok,
      detail: info.detail,
    });
  }
  return rows;
}

async function collectAndroidRows() {
  const artifacts = readArtifactsFromEnv();
  if (artifacts.length === 0) {
    return [
      {
        label: "Android bundle artifacts",
        ok: false,
        detail:
          "No PERDURA_TAURI_EXPECTED_ARTIFACTS configured. Provide built APK/AAB paths to audit.",
      },
    ];
  }
  const rows = [];
  for (const artifact of artifacts) {
    const info = await fileInfo(artifact);
    rows.push({
      label: "Android bundle artifact",
      ok: info.ok,
      detail: info.detail,
    });
  }
  return rows;
}

function printRows(mode, rows) {
  console.log(`Native artifact check: ${mode}`);
  for (const row of rows) {
    const prefix = row.ok ? "OK " : "MISS";
    console.log(`${prefix}  ${row.label}: ${row.detail}`);
  }
}

const mode = readMode();
const rows = mode === "desktop" ? await collectDesktopRows() : await collectAndroidRows();
printRows(mode, rows);

if (rows.some((row) => !row.ok)) {
  process.exit(1);
}
