import { execFileSync } from "node:child_process";
import packageJson from "../package.json" with { type: "json" };

function readMode() {
  const mode = process.argv[2]?.trim();
  if (mode === "desktop" || mode === "android") {
    return mode;
  }
  console.error("Usage: node ./scripts/collect-native-env.mjs <desktop|android>");
  process.exit(2);
}

function commandVersion(command, args = ["--version"]) {
  try {
    return execFileSync(command, args, {
      encoding: "utf-8",
      stdio: ["ignore", "pipe", "pipe"],
    }).trim();
  } catch {
    return `${command} not found`;
  }
}

function printCommonEnvironment() {
  const npmCommand = process.platform === "win32" ? "npm.cmd" : "npm";
  console.log(`host_os: ${process.platform}`);
  console.log(`host_arch: ${process.arch}`);
  console.log(`node: ${process.version}`);
  console.log(`npm: ${commandVersion(npmCommand)}`);
  console.log(`cargo: ${commandVersion("cargo")}`);
  console.log(`rustc: ${commandVersion("rustc")}`);
  console.log(
    `tauri_cli_declared: ${
      packageJson.devDependencies?.["@tauri-apps/cli"] ?? "not declared"
    }`,
  );
}

const mode = readMode();

console.log(`native_env_mode: ${mode}`);
printCommonEnvironment();

if (mode === "desktop") {
  console.log(
    `expected_artifacts: ${process.env.PERDURA_TAURI_EXPECTED_ARTIFACTS?.trim() || "not set"}`,
  );
  process.exit(0);
}

console.log(`java: ${commandVersion("java", ["-version"])}`);
console.log(`adb: ${commandVersion("adb", ["version"])}`);
console.log(`sdkmanager: ${commandVersion("sdkmanager", ["--version"])}`);
console.log(
  `expected_artifacts: ${process.env.PERDURA_TAURI_EXPECTED_ARTIFACTS?.trim() || "not set"}`,
);
console.log(
  `remote_base_url: ${process.env.PERDURA_REMOTE_BASE_URL?.trim() || "not set"}`,
);
