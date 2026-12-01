import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { readFile, writeFile } from "node:fs/promises";
import { resolve, join } from "node:path";
import { fileURLToPath } from "node:url";
import { selectLicense } from "../../../apps/dashboard-desktop/scripts/license-policy.mjs";
import { npmProductionPackages, pinnedCargoBinary } from "../../../apps/dashboard-desktop/scripts/third-party-notices.mjs";

import { pluginUiPackages } from "../../../apps/dashboard-web/scripts/plugin-ui-assets.mjs";

const readJson = async (path) => JSON.parse(await readFile(path, "utf8"));
const readToml = (path) => JSON.parse(execFileSync("uv", ["run", "--no-sync", "python", "-c", "import json,sys,tomllib; print(json.dumps(tomllib.load(open(sys.argv[1], 'rb'))))", path], { encoding: "utf8" }));

function pythonProductionGraph(lock) {
  const pending = lock.manifest.members.map((name) => ({ name }));
  const seen = new Set();
  const found = [];
  while (pending.length > 0) {
    const dependency = pending.pop();
    const matches = lock.package.filter((item) => item.name === dependency.name && (dependency.version === undefined || item.version === dependency.version) && (dependency.source === undefined || JSON.stringify(item.source) === JSON.stringify(dependency.source)));
    if (matches.length === 0) throw new Error(`license-policy: unresolved Python dependency ${dependency.name}`);
    for (const item of matches) {
      const key = `${item.name}@${item.version}:${JSON.stringify(item.source)}`;
      if (seen.has(key)) continue;
      seen.add(key);
      pending.push(...(item.dependencies ?? []), ...Object.values(item["optional-dependencies"] ?? {}).flat());
      found.push(item);
    }
  }
  return found;
}

export function pythonProductionPackages(lock, metadata) {
  if (JSON.stringify(metadata.members) !== JSON.stringify(lock.manifest.members)) throw new Error("license-policy: stale Python workspace metadata");
  return pythonProductionGraph(lock).flatMap((item) => {
    if (item.source.registry === undefined) {
      if (!lock.manifest.members.includes(item.name) || (item.source.editable === undefined && item.source.virtual === undefined)) throw new Error(`license-policy: unreviewed Python source ${item.name} ${item.version}`);
      return [];
    }
    const pins = metadata.packages.filter((row) => row.name === item.name && row.version === item.version);
    const pin = pins[0];
    const artifacts = [...(item.wheels ?? []), ...(item.sdist ? [item.sdist] : [])];
    if (pins.length !== 1 || pin.source !== item.sdist?.url || !artifacts.some((artifact) => artifact.url === pin.artifact.url && artifact.hash === pin.artifact.hash) || !/^[0-9a-f]{64}$/u.test(pin.metadata.sha256)) {
      throw new Error(`license-policy: ${item.name} ${item.version}: missing/stale artifact-bound Python license metadata`);
    }
    return [{ name: item.name, version: item.version, license: pin.license, source: item.sdist?.url, ecosystem: "python" }];
  });
}

export async function repositoryComponents(root) {
  const lock = readToml(join(root, "uv.lock"));
  const python = pythonProductionPackages(lock, await readJson(join(root, "release/python-license-metadata.json")));
  const npmLock = await readJson(join(root, "package-lock.json"));
  const npm = await pluginUiPackages(join(root, "apps/dashboard-web/vendor/plugin-ui"));
  for (const workspace of ["", ...Object.keys(npmLock.packages).filter((key) => key !== "" && !key.includes("node_modules/"))]) {
    const manifest = await readJson(join(root, workspace, "package.json"));
    if (manifest.license !== "Apache-2.0" || npmLock.packages[workspace].license !== manifest.license) throw new Error(`license-policy: ${workspace || "root"}/package.json must declare Apache-2.0 consistently with the lock`);
    npm.push(...(await npmProductionPackages({ repoRoot: root, lockfile: npmLock, workspace, installed: false })).map((item) => ({ ...item, ecosystem: "npm" })));
  }
  const cargoLockPath = join(root, "apps/dashboard-desktop/src-tauri/Cargo.lock");
  const cargoLockBytes = await readFile(cargoLockPath);
  const cargoLock = readToml(cargoLockPath);
  const cargoMetadata = await readJson(join(root, "release/cargo-license-metadata.json"));
  const locked = cargoLock.package.filter((item) => item.source !== undefined);
  if (cargoMetadata.lockSha256 !== createHash("sha256").update(cargoLockBytes).digest("hex") || locked.length !== cargoMetadata.packages.length) throw new Error("license-policy: stale Cargo license metadata; review the locked graph");
  const crates = locked.map((item) => {
    const matches = cargoMetadata.packages.filter((row) => row.name === item.name && row.version === item.version && row.source === item.source);
    if (matches.length !== 1) throw new Error(`license-policy: ${item.name} ${item.version}: missing Cargo license metadata`);
    return matches[0];
  });
  const toolchain = readToml(join(root, "mise.toml"));
  const uv = await pinnedCargoBinary(join(root, "apps/dashboard-desktop/third-party/uv"), toolchain.tools.uv);
  return [...python, ...npm, ...crates.map((item) => ({ ...item, files: undefined, ecosystem: "cargo" })), { ...uv.root, files: undefined, ecosystem: "cargo" }, ...uv.crates.map((item) => ({ ...item, files: undefined, ecosystem: "cargo" }))];
}

// Refresh is an explicit input-preparation operation. Admission only reads
// these artifact-bound records and never fetches or rewrites them.
async function refreshMetadata(root) {
  const lock = readToml(join(root, "uv.lock"));
  const packages = pythonProductionGraph(lock).filter((item) => item.source.registry !== undefined);
  const records = [];
  for (const item of packages.sort((a, b) => `${a.name}@${a.version}`.localeCompare(`${b.name}@${b.version}`))) {
    const wheel = [...(item.wheels ?? [])].sort((a, b) => a.size - b.size)[0];
    const artifact = wheel ?? item.sdist;
    if (!artifact) throw new Error(`license-policy: ${item.name} ${item.version}: no published artifact`);
    const url = wheel ? `${artifact.url}.metadata` : artifact.url;
    const response = await fetch(url);
    if (!response.ok) throw new Error(`license-policy: metadata fetch failed: ${url}: ${response.status}`);
    const bytes = Buffer.from(await response.arrayBuffer());
    if (!wheel && `sha256:${createHash("sha256").update(bytes).digest("hex")}` !== artifact.hash) throw new Error(`license-policy: changed source archive: ${url}`);
    const extract = `import email.policy,hashlib,io,json,sys,tarfile
from email.parser import BytesParser
raw = sys.stdin.buffer.read()
if sys.argv[1] == "sdist":
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        member = min((m for m in archive.getmembers() if m.name.endswith("/PKG-INFO")), key=lambda m: len(m.name))
        raw = archive.extractfile(member).read()
metadata = BytesParser(policy=email.policy.default).parsebytes(raw)
license = metadata.get("License-Expression") or metadata.get("License") or "; ".join(v for v in metadata.get_all("Classifier", []) if v.startswith("License ::")) or None
if license and ("\\n" in license or len(license) > 180):
    license = "License text SHA-256:" + hashlib.sha256(license.encode()).hexdigest()
print(json.dumps({"license": license, "sha256": hashlib.sha256(raw).hexdigest()}))`;
    const observed = JSON.parse(execFileSync("uv", ["run", "--no-sync", "python", "-c", extract, wheel ? "metadata" : "sdist"], { input: bytes, encoding: "utf8", maxBuffer: 64 * 1024 * 1024 }));
    records.push({ name: item.name, version: item.version, license: observed.license, artifact: { url: artifact.url, hash: artifact.hash }, metadata: { url, sha256: observed.sha256 }, source: item.sdist?.url });
  }
  const cargo = JSON.parse(execFileSync("cargo", ["metadata", "--format-version", "1", "--locked", "--offline", "--manifest-path", join(root, "apps/dashboard-desktop/src-tauri/Cargo.toml")], { encoding: "utf8", maxBuffer: 256 * 1024 * 1024 }));
  const cargoLock = await readFile(join(root, "apps/dashboard-desktop/src-tauri/Cargo.lock"));
  const cargoRecords = cargo.packages.filter((item) => item.source !== null).map(({ name, version, license, source }) => ({ name, version, license, source }));
  await writeFile(join(root, "release/python-license-metadata.json"), `${JSON.stringify({ schemaVersion: 1, members: lock.manifest.members, packages: records }, null, 2)}\n`);
  await writeFile(join(root, "release/cargo-license-metadata.json"), `${JSON.stringify({ schemaVersion: 1, lockSha256: createHash("sha256").update(cargoLock).digest("hex"), packages: cargoRecords }, null, 2)}\n`);
}

async function main(args) {
  const root = resolve(fileURLToPath(new URL("../../..", import.meta.url)));
  if (args.length === 1 && args[0] === "--refresh-metadata") {
    await refreshMetadata(root);
    process.stdout.write(`${JSON.stringify({ schemaVersion: 1, status: "prepared", reviewRequired: true })}\n`);
    return;
  }
  let components;
  if (args.length === 1 && args[0] === "--input") {
    components = JSON.parse(readFileSync(0, "utf8"));
  } else if (args.length === 0 || (args.length === 2 && args[0] === "--repository")) {
    components = await repositoryComponents(args.length === 0 ? resolve(fileURLToPath(new URL("../../..", import.meta.url))) : resolve(args[1]));
  } else throw new Error("usage: check_dependency_licenses.mjs [--repository <root> | --input | --refresh-metadata]");
  const selected = components.map(selectLicense);
  process.stdout.write(`${JSON.stringify({ schemaVersion: 1, status: "passed", components: selected.map(({ name, version, ecosystem, license, selectedLicense }) => ({ name, version, ecosystem, license, selectedLicense })) })}\n`);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main(process.argv.slice(2)).catch((error) => { process.stderr.write(`${error.message}\n`); process.exitCode = 1; });
}


export const localLaunchContracts = Object.freeze({
  "main": Object.freeze({ effect: "data_only", reason: "Reads pinned dependency graphs and archive license metadata; its subprocesses use uv --no-sync and offline cargo metadata, never package installation." }),
});
