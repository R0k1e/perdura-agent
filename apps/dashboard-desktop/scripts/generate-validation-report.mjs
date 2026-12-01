import { execFileSync } from "node:child_process";
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const tauriRoot = resolve(scriptDir, "..");

function readMode() {
  const mode = process.argv[2]?.trim();
  if (mode === "desktop" || mode === "android") {
    return mode;
  }
  console.error("Usage: node ./scripts/generate-validation-report.mjs <desktop|android>");
  process.exit(2);
}

function npmExecutable() {
  const configured = process.env.PERDURA_VALIDATION_REPORT_NPM_BIN?.trim();
  if (configured) {
    return configured;
  }
  return process.platform === "win32" ? "npm.cmd" : "npm";
}

function shouldRunRemoteSmoke() {
  return Boolean(process.env.PERDURA_REMOTE_BASE_URL?.trim());
}

function runCommand(scriptName) {
  try {
    const output = execFileSync(
      npmExecutable(),
      ["run", scriptName],
      {
        cwd: tauriRoot,
        encoding: "utf-8",
        env: process.env,
        stdio: ["ignore", "pipe", "pipe"],
      },
    );
    return { ok: true, output };
  } catch (error) {
    const stdout =
      typeof error === "object" && error !== null && "stdout" in error
        ? String(error.stdout ?? "")
        : "";
    const stderr =
      typeof error === "object" && error !== null && "stderr" in error
        ? String(error.stderr ?? "")
        : "";
    const status =
      typeof error === "object" &&
      error !== null &&
      "status" in error &&
      typeof error.status === "number"
        ? error.status
        : 1;
    return {
      ok: false,
      output: `${stdout}${stderr}`,
      status,
    };
  }
}

function commandsForMode(mode) {
  if (mode === "desktop") {
    return [
      { title: "Environment", script: "env:desktop" },
      { title: "Toolchain doctor", script: "doctor:desktop" },
      { title: "Artifact audit", script: "artifacts:desktop" },
      { title: "Unified validation", script: "validate:desktop" },
    ];
  }

  const commands = [
    { title: "Environment", script: "env:android" },
    { title: "Toolchain doctor", script: "doctor:android" },
    { title: "Artifact audit", script: "artifacts:android" },
    { title: "Unified validation", script: "validate:android" },
  ];
  if (shouldRunRemoteSmoke()) {
    commands.push({ title: "Remote smoke", script: "smoke:remote" });
  }
  return commands;
}

function markdownForMode(mode, results) {
  const lines = [];
  lines.push(`# ${mode === "desktop" ? "Desktop" : "Android"} validation report`);
  lines.push("");
  lines.push(`Generated from: \`apps/dashboard-desktop\``);
  lines.push(`Host platform: \`${process.platform}/${process.arch}\``);
  if (mode === "android") {
    lines.push(`Remote base URL: \`${process.env.PERDURA_REMOTE_BASE_URL?.trim() || "not set"}\``);
  }
  lines.push("");

  for (const result of results) {
    const statusLabel = result.ok ? "PASS" : `FAIL (exit ${result.status ?? 1})`;
    lines.push(`## ${result.title}`);
    lines.push("");
    lines.push(`- command: \`npm run ${result.script}\``);
    lines.push(`- status: ${statusLabel}`);
    lines.push("");
    lines.push("```text");
    lines.push(result.output.trimEnd());
    lines.push("```");
    lines.push("");
  }

  const overallOk = results.every((result) => result.ok);
  lines.push(`Overall status: ${overallOk ? "PASS" : "FAIL"}`);
  lines.push("");
  return lines.join("\n");
}

function outputPathForMode(mode) {
  const configured = process.env.PERDURA_VALIDATION_REPORT_PATH?.trim();
  if (configured) {
    return resolve(tauriRoot, configured);
  }
  return resolve(tauriRoot, `${mode}-validation-report.md`);
}

const mode = readMode();
const results = commandsForMode(mode).map((command) => ({
  title: command.title,
  script: command.script,
  ...runCommand(command.script),
}));
const markdown = markdownForMode(mode, results);
const outputPath = outputPathForMode(mode);

mkdirSync(dirname(outputPath), { recursive: true });
writeFileSync(outputPath, markdown, { encoding: "utf-8" });
console.log(`Wrote validation report: ${outputPath}`);

if (results.some((result) => !result.ok)) {
  process.exit(1);
}
