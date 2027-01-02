// The one desktop release build: a macOS arm64 app carrying its own Runtime,
// built from a clean tree whose versions agree with the release tag.
//
//   node ./scripts/build-desktop-release.mjs --tag vX.Y.Z
//
// stdout is one JSON line naming the asset and its SHA-256; progress and child
// output go to stderr. The default build seals the app with an ad-hoc signature.

import { execFile, spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { createReadStream, existsSync } from "node:fs";
import { cp, mkdir, mkdtemp, readdir, readFile, readlink, realpath, rename, rm, rmdir, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import {
  NOTICES_FILE_NAME,
  PINNED_ROOT,
  cargoCrates,
  npmProductionPackages,
  pinnedCargoBinary,
  pinnedPythonRuntime,
  pinnedSpdxTexts,
  pythonDistributions,
  readBundleMaterial,
  writeAppLicenseMaterial,
  verifyAppLicenseMaterial,
  withStandardTexts,
  withPythonLicenseChoices,
} from "./third-party-notices.mjs";

import { pluginUiPackages } from "../../dashboard-web/scripts/plugin-ui-assets.mjs";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const tauriRoot = resolve(scriptDir, "..");
const srcTauriRoot = resolve(tauriRoot, "src-tauri");
const repoRoot = resolve(tauriRoot, "../..");
const runtimeTarget = resolve(srcTauriRoot, "target/runtime");
const RUNTIME_READY_LINE = "[api] resident ApplicationServices ready";
const SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin";
const SMOKE_READY_TIMEOUT_MS = 180_000;

// Where the bundled Runtime lives inside the app. The Rust shell's
// `bundled_runtime_launch` starts it from the same layout.
export const BUNDLE_RESOURCES = { "target/runtime/": "runtime/" };
export const BUNDLED_RUNTIME_IMPORTS = ["types", "socket", "sqlite3", "urllib", "perdura"];

export function bundledRuntimeLaunch(appPath) {
  const runtimeRoot = join(appPath, "Contents/Resources/runtime");
  const interpreterBin = join(runtimeRoot, "python/bin");
  return {
    program: join(interpreterBin, "python3"),
    path: `${join(runtimeRoot, "bin")}:${interpreterBin}:${SYSTEM_PATH}`,
  };
}

// The installed Runtime seeds Task environments from wheel RECORD files.
// Retained distributions must keep everything they record, including tests.
const SITE_PACKAGES_REMOVED_ENTRIES = ["Cython", "pyximport", "pip", "cython.py"];
const SITE_PACKAGES_REMOVED_METADATA = /^(cython|pip)-[^/]+\.dist-info$/iu;
const SITE_PACKAGES_REMOVED_BYTECODE = /^cython\..*\.pyc$/iu;
const STDLIB_REMOVED_ENTRIES = ["test"];
// The console scripts the removed pip and Cython installed next to python3.
const INTERPRETER_BIN_REMOVED_SCRIPTS = /^(pip(3(\.\d+)?)?|cython|cythonize|cygdb)$/u;
// uv's CPython declares no lower floor for Apple Silicon than macOS 11, and
// ULMO (LZMA) images need macOS 10.15; tauri.conf.json declares 11.0.
const DMG_FORMAT = "ULMO";

async function stdlibRoot(runtimeRoot) {
  const lib = join(runtimeRoot, "python/lib");
  const [version] = (await readdir(lib, { withFileTypes: true }))
    .filter((entry) => entry.isDirectory() && /^python3\.\d+$/u.test(entry.name))
    .map((entry) => entry.name);
  if (version === undefined) {
    throw new Error(`build-desktop-release: no python3.x standard library under ${lib}`);
  }
  return join(lib, version);
}

// Removes the standard library's test suite and whole build-only distributions.
export async function pruneRuntimeTree(runtimeRoot) {
  const stdlib = await stdlibRoot(runtimeRoot);
  const sitePackages = join(stdlib, "site-packages");
  const removed = [];
  for (const name of STDLIB_REMOVED_ENTRIES) {
    await rm(join(stdlib, name), { recursive: true, force: true });
    removed.push(name);
  }
  for (const name of SITE_PACKAGES_REMOVED_ENTRIES) {
    await rm(join(sitePackages, name), { recursive: true, force: true });
    removed.push(`site-packages/${name}`);
  }
  for (const entry of await readdir(sitePackages)) {
    if (SITE_PACKAGES_REMOVED_METADATA.test(entry)) {
      await rm(join(sitePackages, entry), { recursive: true, force: true });
      removed.push(`site-packages/${entry}`);
    }
  }
  const bytecode = join(sitePackages, "__pycache__");
  for (const entry of await readdir(bytecode).catch(() => [])) {
    if (SITE_PACKAGES_REMOVED_BYTECODE.test(entry)) {
      await rm(join(bytecode, entry), { force: true });
      removed.push(`site-packages/__pycache__/${entry}`);
    }
  }
  const interpreterBin = join(runtimeRoot, "python/bin");
  for (const entry of await readdir(interpreterBin).catch(() => [])) {
    if (INTERPRETER_BIN_REMOVED_SCRIPTS.test(entry)) {
      await rm(join(interpreterBin, entry), { force: true });
      removed.push(`bin/${entry}`);
    }
  }
  return removed;
}

async function recompressDmg(dmgPath) {
  const converted = `${dmgPath}.${DMG_FORMAT.toLowerCase()}.dmg`;
  await rm(converted, { force: true });
  await run("hdiutil", ["convert", dmgPath, "-format", DMG_FORMAT, "-o", converted]);
  await rename(converted, dmgPath);
  const info = capture("hdiutil", ["imageinfo", dmgPath]);
  if (!new RegExp(`^Format: ${DMG_FORMAT}$`, "mu").test(info)) {
    throw new Error(`build-desktop-release: ${dmgPath} is not a ${DMG_FORMAT} image`);
  }
}

async function withMountedDesktopDmg(dmgPath, inspect) {
  const mountpoint = await realpath(await mkdtemp(join(tmpdir(), "perdura-desktop-image-")));
  let attached = false;
  let device;
  try {
    const plist = capture("hdiutil", ["attach", dmgPath, "-readonly", "-nobrowse", "-plist", "-mountpoint", mountpoint], { timeout: 120_000 });
    attached = true;
    const mounted = JSON.parse(capture("plutil", ["-convert", "json", "-o", "-", "-"], { input: plist, timeout: 10_000 }));
    const entity = mounted["system-entities"]?.find((item) => item["mount-point"] === mountpoint);
    if (typeof entity?.["dev-entry"] !== "string" || !entity["dev-entry"].startsWith("/dev/")) {
      throw new Error(`build-desktop-release: attach did not identify the exact mount ${mountpoint}`);
    }
    device = entity["dev-entry"];
    return await inspect(mountpoint);
  } finally {
    if (attached) await run("hdiutil", ["detach", device ?? mountpoint], { timeout: 120_000 });
    await rmdir(mountpoint);
  }
}

export async function verifyInstalledDesktopDmg(
  dmgPath, version, expectedLicenses, modelAcceptance, { publicDistribution = false } = {},
) {
  if (publicDistribution) {
    await run("xcrun", ["stapler", "validate", dmgPath]);
  }
  const installRoot = await mkdtemp(join(tmpdir(), "perdura-desktop-install-"));
  const applications = join(installRoot, "Applications");
  const appName = "Perdura.app";
  const installedApp = join(applications, appName);
  try {
    await mkdir(applications);
    const licenses = await withMountedDesktopDmg(dmgPath, async (mountpoint) => {
      const mountedApp = join(mountpoint, appName);
      await verifyDesktopSignature(mountedApp);
      const material = expectedLicenses === undefined
        ? null
        : await verifyAppLicenseMaterial(mountedApp, expectedLicenses);
      await run("ditto", [mountedApp, installedApp], { timeout: 120_000 });
      return material;
    });
    await verifyDesktopSignature(installedApp);
    if (publicDistribution) {
      // An Actions artifact download does not carry a browser quarantine
      // attribute. Assess the copy under the same quarantine policy.
      const downloadedAt = Math.floor(Date.now() / 1000).toString(16);
      await run("xattr", [
        "-w", "com.apple.quarantine", `0081;${downloadedAt};Perdura Install Smoke;`,
        installedApp,
      ]);
      await run("spctl", ["--assess", "--type", "execute", "--verbose=2", installedApp]);
    }
    await verifyRuntimeLinks(installedApp);
    const info = join(installedApp, "Contents/Info.plist");
    const installedVersion = capture("plutil", ["-extract", "CFBundleShortVersionString", "raw", "-o", "-", info]).trim();
    if (installedVersion !== version) {
      throw new Error(`installed App version ${installedVersion} does not match ${version}`);
    }
    const smoke = await smokeBundledRuntime(installedApp, version, modelAcceptance);
    await verifyDesktopSignature(installedApp);
    return { licenses, smoke };
  } finally {
    await rm(installRoot, { recursive: true, force: true });
  }
}

async function verifyDesktopSignature(appPath) {
  await run("codesign", ["--verify", "--deep", "--strict", appPath]);
}

export async function sealDesktopApp(appPath, identity) {
  if (identity === undefined) {
    await run("codesign", ["--force", "--sign", "-", appPath]);
  } else {
    const options = ["--force", "--options", "runtime", "--timestamp", "--sign", identity];
    const runtime = join(appPath, "Contents/Resources/runtime");
    for (const entry of await readdir(runtime, { recursive: true, withFileTypes: true })) {
      if (!entry.isFile()) continue;
      const path = join(entry.parentPath, entry.name);
      if (!/\.(?:so|dylib)$/u.test(entry.name) && ((await stat(path)).mode & 0o111) === 0) {
        continue;
      }
      if (!capture("file", ["-b", path]).startsWith("Mach-O")) continue;
      await run("codesign", [...options, path]);
    }
    await run("codesign", [...options, appPath]);
  }
  await verifyDesktopSignature(appPath);
}

function publicSigningConfiguration(env) {
  const identity = env.PERDURA_MACOS_SIGNING_IDENTITY;
  const profile = env.PERDURA_MACOS_NOTARY_PROFILE;
  if (!identity && !profile) return undefined;
  if (!identity?.startsWith("Developer ID Application: ") || !profile) {
    throw new Error("Public macOS distribution requires a Developer ID Application identity and a notarytool keychain profile");
  }
  return { identity, profile, keychain: env.PERDURA_MACOS_NOTARY_KEYCHAIN };
}

async function notarizeDesktopDmg(dmgPath, { identity, profile, keychain }) {
  await run("codesign", ["--force", "--timestamp", "--sign", identity, dmgPath]);
  await run("xcrun", [
    "notarytool", "submit", dmgPath, "--keychain-profile", profile, "--wait",
    ...(keychain ? ["--keychain", keychain] : []),
  ]);
  await run("xcrun", ["stapler", "staple", dmgPath]);
}

async function verifyRuntimeLinks(appPath) {
  const runtime = join(await realpath(appPath), "Contents/Resources/runtime");
  if (await realpath(runtime) !== runtime) {
    throw new Error("Installed Runtime root must be a directory inside the bundle");
  }
  for (const entry of await readdir(runtime, { recursive: true, withFileTypes: true })) {
    if (!entry.isSymbolicLink()) continue;
    const link = join(entry.parentPath, entry.name);
    if (isAbsolute(await readlink(link))) {
      throw new Error(`Installed Runtime contains an absolute link: ${relative(runtime, link)}`);
    }
    const target = relative(runtime, await realpath(link));
    if (target === ".." || target.startsWith("../") || isAbsolute(target)) {
      throw new Error(`Installed Runtime link leaves the bundle: ${relative(runtime, link)}`);
    }
  }
}

export function parseTag(argv) {
  const index = argv.indexOf("--tag");
  const tag = index === -1 ? undefined : argv[index + 1];
  if (tag === undefined || !/^v\d+\.\d+\.\d+([-.][0-9A-Za-z.]+)?$/u.test(tag)) {
    throw new Error("build-desktop-release: pass --tag vX.Y.Z");
  }
  return tag;
}

function log(message) {
  process.stderr.write(`[build-desktop-release] ${message}\n`);
}

function capture(command, args, options = {}) {
  const result = spawnSync(command, args, {
    cwd: repoRoot,
    encoding: "utf-8",
    ...options,
  });
  if (result.status !== 0) {
    throw new Error(
      `${command} ${args.join(" ")} failed with exit code ${result.status}\n${result.stderr}`,
    );
  }
  return result.stdout.trim();
}

function run(command, args, options = {}) {
  log(`$ ${command} ${args.join(" ")}`);
  return new Promise((resolvePromise, rejectPromise) => {
    const child = spawn(command, args, {
      cwd: repoRoot,
      stdio: ["ignore", process.stderr, process.stderr],
      ...options,
    });
    child.once("error", rejectPromise);
    child.once("exit", (code, signal) => {
      if (code === 0) {
        resolvePromise();
        return;
      }
      rejectPromise(
        new Error(`${command} ${args.join(" ")} failed (code=${code}, signal=${signal})`),
      );
    });
  });
}

function requireCleanTree() {
  const status = capture("git", ["status", "--porcelain"]);
  if (status.length > 0) {
    throw new Error(`build-desktop-release: the tree has uncommitted changes:\n${status}`);
  }
}

function tagCommit(tag) {
  const result = spawnSync("git", ["rev-parse", "--verify", "--quiet", `refs/tags/${tag}^{commit}`], {
    cwd: repoRoot,
    encoding: "utf-8",
  });
  return result.status === 0 ? result.stdout.trim() : null;
}

async function buildRuntimeBundle(commit, version) {
  const workRoot = await mkdtemp(join(tmpdir(), "perdura-desktop-runtime-"));
  try {
    const wheels = join(workRoot, "wheels");
    await run("uv", [
      "run",
      "--no-sync",
      "python",
      ".github/ci/release/python_release.py",
      "build",
      "--output-dir",
      wheels,
      "--source-sha",
      commit,
    ]);

    const pythonVersion = (await readFile(join(repoRoot, ".python-version"), "utf-8")).trim();
    const pythonInstall = join(workRoot, "python");
    await run("uv", ["python", "install", pythonVersion, "--install-dir", pythonInstall, "--no-bin"]);
    const [installation] = (await readdir(pythonInstall, { withFileTypes: true }))
      .filter((entry) => entry.isDirectory() && entry.name.startsWith("cpython-"))
      .map((entry) => join(pythonInstall, entry.name));
    if (installation === undefined) {
      throw new Error(`build-desktop-release: uv installed no CPython under ${pythonInstall}`);
    }

    await rm(runtimeTarget, { recursive: true, force: true });
    await mkdir(join(runtimeTarget, "bin"), { recursive: true });
    await cp(installation, join(runtimeTarget, "python"), {
      recursive: true,
      verbatimSymlinks: true,
    });
    const interpreter = join(runtimeTarget, "python/bin/python3");

    const requirements = join(workRoot, "requirements.txt");
    await run("uv", [
      "export",
      "--frozen",
      "--no-dev",
      "--no-hashes",
      "--no-emit-workspace",
      "--package",
      "perdura-cli",
      "--format",
      "requirements-txt",
      "--output-file",
      requirements,
    ]);
    const wheelFiles = (await readdir(wheels))
      .filter((name) => name.endsWith(".whl"))
      .map((name) => join(wheels, name));
    await run("uv", [
      "pip",
      "install",
      "--python",
      interpreter,
      "--break-system-packages",
      "--no-deps",
      "--requirements",
      requirements,
      ...wheelFiles,
    ]);
    const pruned = await pruneRuntimeTree(runtimeTarget);
    log(`pruned ${pruned.length} test and build-only entries from the bundled Runtime`);
    // A Task venv shares this standard library. Some Python launches use -I
    // and ignore PYTHONDONTWRITEBYTECODE, so ship the stdlib caches sealed
    // while leaving third-party distribution caches out of the bundle.
    const stdlib = await stdlibRoot(runtimeTarget);
    await run(interpreter, [
      "-B", "-S", "-m", "compileall", "-q", "--invalidation-mode", "checked-hash",
      "-s", stdlib, "-x", "(^|/)site-packages(/|$)", stdlib,
    ]);

    const uvPath = capture("sh", ["-c", "command -v uv"]);
    await cp(uvPath, join(runtimeTarget, "bin/uv"));
    const uvVersion = capture(uvPath, ["--version"]);
    await writeFile(
      join(runtimeTarget, "BUILD.json"),
      `${JSON.stringify({ commit, version, python_version: pythonVersion, uv_version: uvVersion }, null, 2)}\n`,
    );
  } finally {
    await rm(workRoot, { recursive: true, force: true });
  }
}

async function stopChild(child) {
  if (child.pid === undefined) {
    return false;
  }
  if (child.exitCode === null && child.signalCode === null) {
    const exited = new Promise((resolvePromise) => child.once("exit", resolvePromise));
    child.stdin.end();
    const timer = setTimeout(() => child.kill("SIGKILL"), 15_000);
    await exited;
    clearTimeout(timer);
  }
  return child.exitCode === 0;
}

// Start the Runtime from inside the built app, with the PATH a Finder launch
// gives it, a temporary home, and a temporary instance, and require it to
// reach resident-ready, answer the startup health profile, and carry the app's
// version.
export async function overlayBundledRuntime(appPath) {
  const destination = join(appPath, "Contents/Resources/runtime");
  await rm(destination, { recursive: true, force: true });
  await cp(runtimeTarget, destination, { recursive: true, verbatimSymlinks: true });
}

const DASHBOARD_WORKSPACE = "apps/dashboard-web";
const DESKTOP_TARGET = "aarch64-apple-darwin";

// Writes THIRD_PARTY_NOTICES.txt into the app from the Dashboard's npm
// production dependencies, the desktop crate's Rust dependencies for the
// release target, the bundled Runtime's Python distributions, and the pinned
// license files of the bundled CPython build and bin/uv.
export async function writeThirdPartyNotices(appPath, version) {
  const lockfile = JSON.parse(await readFile(join(repoRoot, "package-lock.json"), "utf-8"));
  const npmPackages = await npmProductionPackages({
    repoRoot,
    lockfile,
    workspace: DASHBOARD_WORKSPACE,
  });
  const metadata = JSON.parse(
    capture(
      "cargo",
      [
        "metadata",
        "--format-version",
        "1",
        "--locked",
        "--offline",
        "--filter-platform",
        DESKTOP_TARGET,
        "--manifest-path",
        join(srcTauriRoot, "Cargo.toml"),
      ],
      { maxBuffer: 256 * 1024 * 1024 },
    ),
  );
  const runtimeRoot = join(appPath, "Contents/Resources/runtime");
  const stdlib = await stdlibRoot(runtimeRoot);
  const inBundle = (path) => path.slice(appPath.length + 1);
  const build = JSON.parse(await readFile(join(runtimeRoot, "BUILD.json"), "utf-8"));
  const spdx = await pinnedSpdxTexts(join(PINNED_ROOT, "spdx"));
  const uvVersion = capture(join(runtimeRoot, "bin/uv"), ["--version"]).split(" ")[1];
  const uv = await pinnedCargoBinary(join(PINNED_ROOT, "uv"), uvVersion);
  const pythonComponents = await pinnedPythonRuntime(join(PINNED_ROOT, "python-build-standalone"), {
    release: (await readFile(join(runtimeRoot, "python/BUILD"), "utf-8")).trim(),
    pythonVersion: build.python_version,
  });
  const pythonLicenseMetadata = JSON.parse(await readFile(join(repoRoot, "release/python-license-metadata.json"), "utf8"));
  const desktopCrates = withStandardTexts(await cargoCrates(metadata), spdx);
  const ispdbPath = inBundle(join(stdlib, "site-packages/perdura/plugins/builtin/email/ispdb_snapshot.json"));
  const ispdbMaterial = await readBundleMaterial(appPath, ispdbPath, "Thunderbird ISPDB");
  const ispdb = { path: ispdbPath, sha256: ispdbMaterial.sha256, ...JSON.parse(ispdbMaterial.bytes.toString("utf-8")).header };
  const expected = await writeAppLicenseMaterial(appPath, {
    product: `Perdura ${version}`,
    npmPackages: withStandardTexts([...npmPackages, ...await pluginUiPackages()], spdx),
    crates: desktopCrates,
    ispdb,
    python: {
      interpreterPath: inBundle(join(runtimeRoot, "python")),
      interpreterLicense: inBundle(join(stdlib, "LICENSE.txt")),
      components: pythonComponents,
      sitePackages: inBundle(join(stdlib, "site-packages")),
      distributions: withPythonLicenseChoices(await pythonDistributions(join(stdlib, "site-packages")), pythonLicenseMetadata, spdx),
    },
    uv: {
      path: inBundle(join(runtimeRoot, "bin/uv")),
      root: withStandardTexts([uv.root], spdx)[0],
      crates: withStandardTexts(uv.crates, spdx),
    },
  }, await readFile(join(repoRoot, "LICENSE")));
  const destination = join(appPath, "Contents/Resources", NOTICES_FILE_NAME);
  return { path: destination, npm: npmPackages.length, crates: desktopCrates.length + uv.crates.length, expected };
}

export function assertBundledInterpreter(appPath, version) {
  const launch = bundledRuntimeLaunch(appPath);
  const stdlib = join(appPath, "Contents/Resources/runtime/python/lib");
  const typesPath = join(stdlib, "python3.13", "types.py");
  if (!existsSync(typesPath)) {
    throw new Error(`build-desktop-release: missing ${typesPath}`);
  }
  capture(
    launch.program,
    ["-c", `import ${BUNDLED_RUNTIME_IMPORTS.join(", ")}`],
    { env: { PATH: launch.path, PYTHONDONTWRITEBYTECODE: "1" } },
  );
  const installed = capture(launch.program, [
    "-c",
    "import importlib.metadata as m; print(m.version('perdura'))",
  ], { env: { PATH: launch.path, PYTHONDONTWRITEBYTECODE: "1" } });
  if (installed !== version) {
    throw new Error(`bundled perdura is ${installed}, the app is ${version}`);
  }
}

export async function writeDesktopDmg(appPath, dmgPath) {
  await mkdir(dirname(dmgPath), { recursive: true });
  const draft = `${dmgPath}.udzo.dmg`;
  await rm(draft, { force: true });
  try {
    await run("uv", [
      "run", "--locked", "--script", join(scriptDir, "dmg_layout.py"), appPath, draft,
    ]);
    await rename(draft, dmgPath);
  } finally {
    await rm(draft, { force: true });
  }
}

export function smokeStartupReadiness(health, responseOk) {
  // A blank instance has no default model, so the aggregate health.status may
  // be failed. The smoke's readiness condition is a well-formed startup
  // profile whose runtime.phase item is ok: the Host is serving.
  if (!responseOk || health?.profile !== "startup" || !Array.isArray(health.items)) {
    throw new Error(
      `bundled Runtime health was invalid: ok=${responseOk} ${JSON.stringify(health)}`,
    );
  }
  const runtimePhase = health.items.find((item) => item?.id === "runtime.phase");
  if (runtimePhase?.status !== "ok") {
    throw new Error(
      `bundled Runtime was not ready: runtime.phase=${JSON.stringify(runtimePhase)}`,
    );
  }
  return { profile: health.profile, runtime_phase: runtimePhase.status };
}

export function knownAnswerVerdict(result, model) {
  if (result?.outcome !== "completed" || result.answer !== "42") {
    throw new Error(
      `Installed Runtime did not complete the known-answer Task with "42": ${JSON.stringify({
        outcome: result?.outcome, answer: result?.answer, error: result?.error,
      })}`,
    );
  }
  return { model, outcome: result.outcome, answer: result.answer };
}

function runModelCommand(program, args, options, label, input) {
  return new Promise((resolvePromise, rejectPromise) => {
    const process = execFile(program, args, options, (error, stdout) => {
      if (error) {
        rejectPromise(new Error(`Installed Runtime ${label} failed (code=${error.code ?? "unknown"})`));
        return;
      }
      try {
        resolvePromise(JSON.parse(stdout));
      } catch {
        rejectPromise(new Error(`Installed Runtime ${label} returned invalid JSON`));
      }
    });
    process.stdin.on("error", rejectPromise);
    process.stdin.end(input);
  });
}

export async function smokeBundledRuntime(appPath, version, modelAcceptance) {
  const launch = bundledRuntimeLaunch(appPath);
  assertBundledInterpreter(appPath, version);

  const smokeRoot = await mkdtemp(join(tmpdir(), "perdura-desktop-smoke-"));
  const instanceRoot = join(smokeRoot, "instance");
  const smokeEnvironment = {
    PATH: launch.path, HOME: smokeRoot, TMPDIR: smokeRoot, PYTHONDONTWRITEBYTECODE: "1",
  };
  const command = ["-m", "perdura", "--instance", instanceRoot];
  const commandOptions = { cwd: smokeRoot, env: smokeEnvironment, timeout: SMOKE_READY_TIMEOUT_MS };
  const modelId = "release-smoke";
  let child;
  let output = "";
  try {
    if (modelAcceptance !== undefined) {
      if (!modelAcceptance.model?.trim() || !modelAcceptance.apiKey?.trim()) {
        throw new Error("Installed model acceptance requires a model and a dedicated API key");
      }
      const configured = await runModelCommand(launch.program, [
        ...command, "provider", "set", "--protocol", "openai", "--model", modelAcceptance.model,
        "--model-id", modelId, "--api-key-stdin", "--default",
        ...(modelAcceptance.apiBase ? ["--api-base", modelAcceptance.apiBase] : []),
      ], commandOptions, "model setup", `${modelAcceptance.apiKey}\n`);
      if (configured.default_model_id !== modelId) {
        throw new Error("Installed Runtime did not select the configured model");
      }
    } else {
      capture(launch.program, [
        "-c",
        `import sys
from pathlib import Path
import anyio
from perdura.infra.runtime.execution.task_environment import publish_shared_task_environment
anyio.run(publish_shared_task_environment, Path(sys.argv[1]))`,
        join(smokeRoot, "task-environment-probe"),
      ], commandOptions);
    }
    child = spawn(
      launch.program,
      [...command, "start", "--port", "0", "--no-open", "--stop-on-stdin-eof"],
      { cwd: smokeRoot, env: smokeEnvironment, stdio: ["pipe", "pipe", "pipe"] },
    );
    await new Promise((resolvePromise, rejectPromise) => {
      const timer = setTimeout(
        () => rejectPromise(new Error(`bundled Runtime was not ready in time\n${redactSignInCode(output)}`)),
        SMOKE_READY_TIMEOUT_MS,
      );
      const collect = (chunk) => {
        output += chunk.toString("utf-8");
        if (output.includes(RUNTIME_READY_LINE)) {
          clearTimeout(timer);
          resolvePromise();
        }
      };
      child.stdout.on("data", collect);
      child.stderr.on("data", collect);
      child.once("exit", (code) => {
        clearTimeout(timer);
        rejectPromise(new Error(`bundled Runtime exited before readiness (code=${code})\n${redactSignInCode(output)}`));
      });
      child.once("error", (error) => {
        clearTimeout(timer);
        rejectPromise(error);
      });
    });
    const { origin, token, tokenPath } = JSON.parse(capture(launch.program, [
      "-c",
      `import json
import sys
from pathlib import Path
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.instance_lock import InstanceLock, instance_lock_path
root = Path(sys.argv[1])
holder = InstanceLock.read_live_holder(instance_lock_path(root))
if holder is None or holder.listen_origin is None:
    raise RuntimeError("Installed Host has no bound listener")
token = InstanceApiToken(root)
print(json.dumps({"origin": holder.listen_origin, "token": token.read(), "tokenPath": str(token.path)}))`,
      instanceRoot,
    ], { cwd: smokeRoot, env: smokeEnvironment }));
    const listener = new URL(origin);
    if (listener.origin !== origin || listener.protocol !== "http:" || listener.hostname !== "127.0.0.1" || !listener.port) {
      throw new Error("Installed Host did not report an ephemeral loopback origin");
    }
    const response = await fetch(`${origin}/ui-api/v1/health/check`, {
      body: JSON.stringify({ profile: "startup" }),
      headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
      method: "POST",
      signal: AbortSignal.timeout(10_000),
    });
    const health = await response.json();
    const readiness = smokeStartupReadiness(health, response.ok);
    let modelTask;
    if (modelAcceptance !== undefined) {
      const result = await runModelCommand(launch.program, [
        "-m", "perdura", "run", "Compute 6 * 7. Send me the integer result as one message with no other text.",
        "--name", "Installation smoke Task", "--model", modelId, "--mcp-servers", "[]", "--non-interactive",
        "--connect", origin, "--api-token-file", tokenPath,
      ], commandOptions, "known-answer Task");
      modelTask = knownAnswerVerdict(result, modelAcceptance.model);
    }
    if (!(await stopChild(child))) {
      throw new Error("Installed Runtime did not exit cleanly on stdin EOF");
    }
    const lockState = capture(launch.program, [
      "-c",
      "import sys; from pathlib import Path; from perdura.infra.runtime.instance_lock import InstanceLock, instance_lock_path; print(InstanceLock.observe(instance_lock_path(Path(sys.argv[1]))).state.value)",
      instanceRoot,
    ], { cwd: smokeRoot, env: smokeEnvironment });
    if (lockState !== "not_held") {
      throw new Error("Installed Runtime held its Instance lock after exit");
    }
    return {
      port: Number(listener.port),
      ...readiness,
      task_environment: "ok",
      instance_lock_released: true,
      ...(modelTask ? { model_task: modelTask } : {}),
    };
  } finally {
    if (child !== undefined) await stopChild(child);
    try {
      await rm(smokeRoot, { recursive: true, force: true });
    } catch (error) {
      if (error.code !== "EACCES" && error.code !== "EPERM") throw error;
      capture(launch.program, [
        "-c",
        "import sys; from pathlib import Path; from perdura.infra.runtime.execution.task_environment_cache import remove_tree; remove_tree(Path(sys.argv[1]))",
        smokeRoot,
      ], { env: smokeEnvironment });
      await rm(smokeRoot, { recursive: true, force: true });
    }
  }
}

function redactSignInCode(output) {
  return output.replace(/#code=[^\s]+/gu, "#code=[redacted]");
}

function sha256(path) {
  return new Promise((resolvePromise, rejectPromise) => {
    const hash = createHash("sha256");
    createReadStream(path)
      .on("data", (chunk) => hash.update(chunk))
      .once("error", rejectPromise)
      .once("end", () => resolvePromise(hash.digest("hex")));
  });
}

async function main() {
  const tag = parseTag(process.argv.slice(2));
  requireCleanTree();
  const signing = publicSigningConfiguration(process.env);
  const releaseTool = ["run", "--no-sync", "python", "apps/dashboard-desktop/scripts/desktop_release.py"];
  const version = capture("uv", [...releaseTool, "verify-version", "--tag", tag]);
  const commit = capture("git", ["rev-parse", "HEAD"]);
  const taggedCommit = tagCommit(tag);
  if (taggedCommit !== null && taggedCommit !== commit) {
    throw new Error(`build-desktop-release: ${tag} is ${taggedCommit}, HEAD is ${commit}`);
  }
  if (taggedCommit === null) {
    log(`${tag} does not exist yet: this build is a rehearsal and must not be uploaded`);
  }
  const assets = JSON.parse(capture("uv", [...releaseTool, "expected-artifacts"]));

  await buildRuntimeBundle(commit, version);
  // Bundle the .app only. Tauri's resource walker can drop CPython's lib/
  // and *.so files that the repository gitignore names. Overlay the staged
  // runtime, then smoke the installed copy from the final disk image.
  await run(
    "npm",
    [
      "exec",
      "--offline",
      "--",
      "tauri",
      "build",
      "--bundles",
      "app",
      "--config",
      JSON.stringify({ bundle: { resources: BUNDLE_RESOURCES } }),
    ],
    { cwd: tauriRoot, env: { ...process.env, CI: "true" } },
  );

  const appPath = resolve(tauriRoot, "src-tauri/target/release/bundle/macos/Perdura.app");
  await overlayBundledRuntime(appPath);
  const notices = await writeThirdPartyNotices(appPath, version);
  log(`wrote ${notices.path}: ${notices.npm} npm packages, ${notices.crates} crates`);
  await sealDesktopApp(appPath, signing?.identity);
  const released = [];
  for (const [platform, relative] of Object.entries(assets)) {
    const asset = resolve(tauriRoot, relative);
    await writeDesktopDmg(appPath, asset);
    await recompressDmg(asset);
    if (signing !== undefined) await notarizeDesktopDmg(asset, signing);
    const { licenses, smoke } = await verifyInstalledDesktopDmg(
      asset, version, notices.expected, undefined, { publicDistribution: signing !== undefined },
    );
    released.push({
      licenses,
      smoke,
      platform,
      asset,
      format: DMG_FORMAT,
      distribution: signing === undefined ? "local" : "notarized",
      bytes: (await stat(asset)).size,
      sha256: await sha256(asset),
    });
  }
  process.stdout.write(
    `${JSON.stringify({ schema_version: 1, tag, tagged: taggedCommit !== null, commit, version, assets: released, smoke: released[0]?.smoke })}\n`,
  );
}

if (process.argv[1] !== undefined && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((error) => {
    process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n`);
    process.exit(1);
  });
}
