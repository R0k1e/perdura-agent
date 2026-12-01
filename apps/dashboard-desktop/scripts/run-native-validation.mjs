import { execFileSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const tauriRoot = resolve(scriptDir, "..");

function readMode() {
  const mode = process.argv[2]?.trim();
  if (mode === "desktop" || mode === "android") {
    return mode;
  }
  console.error("Usage: node ./scripts/run-native-validation.mjs <desktop|android>");
  process.exit(2);
}

function npmExecutable() {
  return process.platform === "win32" ? "npm.cmd" : "npm";
}

function runNpmScript(label, scriptName) {
  console.log(`\n==> ${label}`);
  try {
    execFileSync(
      npmExecutable(),
      ["run", scriptName],
      {
        cwd: tauriRoot,
        stdio: "inherit",
        env: process.env,
      },
    );
  } catch (error) {
    const status =
      typeof error === "object" &&
      error !== null &&
      "status" in error &&
      typeof error.status === "number"
        ? error.status
        : 1;
    console.error(`\nNative validation failed during: ${label}`);
    process.exit(status);
  }
}

function shouldRunRemoteSmoke() {
  const baseUrl = process.env.PERDURA_REMOTE_BASE_URL?.trim();
  return Boolean(baseUrl);
}

const mode = readMode();

if (mode === "desktop") {
  runNpmScript("desktop toolchain doctor", "doctor:desktop");
  runNpmScript("desktop native artifacts", "artifacts:desktop");
  console.log("\nDesktop native validation completed.");
  process.exit(0);
}

runNpmScript("android toolchain doctor", "doctor:android");
runNpmScript("android native artifacts", "artifacts:android");
if (shouldRunRemoteSmoke()) {
  runNpmScript("remote Perdura smoke check", "smoke:remote");
} else {
  console.log(
    "\nSkipping remote Perdura smoke check because PERDURA_REMOTE_BASE_URL is not set.",
  );
}
console.log("\nAndroid native validation completed.");
