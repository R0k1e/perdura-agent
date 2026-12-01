import { createHash } from "node:crypto";
import { execFileSync, spawn } from "node:child_process";
import { readFile, mkdir, rename, rm, writeFile } from "node:fs/promises";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const scriptPath = fileURLToPath(import.meta.url);
const webRoot = resolve(dirname(scriptPath), "..");
const repositoryRoot = resolve(webRoot, "../..");
const stampPath = resolve(repositoryRoot, ".cache/dashboard-generated-api/source-fingerprint");

export const GENERATION_INPUTS = Object.freeze([
  "schemas/openapi/public-v1.json",
  "schemas/openapi/ui-v1.json",
  "schemas/openapi/bridge-v1.json",
  "apps/dashboard-web/orval.config.ts",
  "apps/dashboard-web/scripts/ensure-generated-api.mjs",
  "apps/dashboard-web/scripts/finalize-generated-api.mjs",
  "apps/dashboard-web/package.json",
  "package.json",
  "package-lock.json",
]);

export const GENERATED_OUTPUTS = Object.freeze([
  "public/client.ts",
  "public/schemas/index.ts",
  "ui/client.ts",
  "ui/schemas/index.ts",
  "bridge/client.ts",
  "bridge/schemas/index.ts",
]);

export function shouldGenerate({ recorded, expected, outputsPresent }) {
  return !outputsPresent || recorded !== expected;
}

export async function generationFingerprint(root = repositoryRoot) {
  const hash = createHash("sha256");
  for (const relativePath of GENERATION_INPUTS) {
    const absolutePath = resolve(root, relativePath);
    let contents;
    try {
      contents = await readFile(absolutePath);
    } catch (error) {
      throw new Error(
        `[dashboard_generated_api] location=${relativePath} ` +
          `cause=generation input is unreadable context=${String(error)} ` +
          `expected=the checked-in OpenAPI and generator inputs exist`,
        { cause: error },
      );
    }
    hash.update(relativePath);
    hash.update("\0");
    hash.update(contents);
    hash.update("\0");
  }
  hash.update(`node=${process.version}\0`);
  hash.update(`npm=${process.env.npm_config_user_agent ?? "unknown"}\0`);
  return hash.digest("hex");
}

export function generatedOutputsPresent(root = repositoryRoot) {
  return GENERATED_OUTPUTS.every((relativePath) =>
    existsSync(resolve(root, "apps/dashboard-web/src/generated", relativePath)),
  );
}

async function readRecordedFingerprint() {
  try {
    return (await readFile(stampPath, { encoding: "utf8" })).trim();
  } catch {
    return undefined;
  }
}

async function writeFingerprint(fingerprint) {
  await mkdir(dirname(stampPath), { recursive: true });
  const temporaryPath = `${stampPath}.${process.pid}.tmp`;
  await writeFile(temporaryPath, `${fingerprint}\n`, { encoding: "utf8" });
  await rename(temporaryPath, stampPath);
}

export async function ensureGenerated({ force = false } = {}) {
  const expected = await generationFingerprint();
  const recorded = await readRecordedFingerprint();
  const outputsPresent = generatedOutputsPresent();
  if (!force && !shouldGenerate({ recorded, expected, outputsPresent })) {
    return { generated: false, fingerprint: expected };
  }

  await rm(stampPath, { force: true });
  execFileSync(resolve(repositoryRoot, "node_modules/.bin/orval"), [
    "--config", "./orval.config.ts", "--fail-on-warnings",
  ], {
    cwd: webRoot,
    stdio: "inherit",
  });
  execFileSync(process.execPath, ["./scripts/finalize-generated-api.mjs"], {
    cwd: webRoot,
    stdio: "inherit",
  });
  if (!generatedOutputsPresent()) {
    throw new Error(
      "[dashboard_generated_api] location=src/generated " +
        "cause=generator succeeded without all client outputs " +
        "expected=public, ui, and bridge clients",
    );
  }
  if (await generationFingerprint() !== expected) {
    throw new Error(
      "[dashboard_generated_api] location=generation inputs " +
        "cause=inputs changed during generation " +
        "expected=stable inputs before preparing the client again",
    );
  }
  await writeFingerprint(expected);
  return { generated: true, fingerprint: expected };
}

if (process.argv[1] && resolve(process.argv[1]) === scriptPath) {
  const force = process.argv.includes("--force");
  if (process.argv.includes("--generation-owner")) {
    const result = await ensureGenerated({ force });
    console.error(
      `[dashboard_generated_api] ${result.generated ? "generated" : "current"} ` +
        `fingerprint=${result.fingerprint}`,
    );
  } else {
    const owner = spawn("uv", [
      "run", "--no-sync", "python",
      resolve(repositoryRoot, "tools/perdura_development/scripts/validation/dashboard_release_input.py"),
      "--generated-api", repositoryRoot, "--node", process.execPath,
      ...(force ? ["--force"] : []),
    ], { cwd: repositoryRoot, stdio: ["pipe", "inherit", "inherit"] });
    const forwardInterrupt = () => owner.kill("SIGINT");
    const forwardTermination = () => owner.kill("SIGTERM");
    process.on("SIGINT", forwardInterrupt);
    process.on("SIGTERM", forwardTermination);
    try {
      process.exitCode = await new Promise((resolveExit, reject) => {
        owner.once("error", reject);
        owner.once("exit", (code) => resolveExit(code ?? 1));
      });
    } finally {
      process.off("SIGINT", forwardInterrupt);
      process.off("SIGTERM", forwardTermination);
      owner.stdin.destroy();
    }
  }
}


export const localLaunchContracts = Object.freeze({
  "ensureGenerated": Object.freeze({ effect: "prepared_runtime", reason: "Invokes only the existing local orval executable and the checked-in finalizer after dependency preparation; these generate client files without synchronizing or installing packages." }),
  "$entrypoint": Object.freeze({ effect: "prepared_runtime", reason: "Delegates generated API ownership to the checked-in Python release-input authority through uv run --no-sync; it cannot synchronize the Python environment." }),
});
