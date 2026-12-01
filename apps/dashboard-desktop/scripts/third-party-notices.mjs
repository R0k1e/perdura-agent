// THIRD_PARTY_NOTICES.txt for the desktop app, assembled from what the build
// already installed: the npm lockfile and node_modules, `cargo metadata` with
// the local cargo registry sources, the bundled interpreter's site-packages,
// and the pinned upstream license files committed under ../third-party (the
// python-build-standalone release licenses, bin/uv's crate listing and SPDX
// License List texts). Nothing is downloaded and no license text is invented:
// npm/Rust packages without license files receive the pinned SPDX texts they
// declare. Python distributions retain upstream bytes or exact-version source
// supplements. Notices that cannot be completed are refused.
//
// `node third-party-notices.mjs vendor-cargo --metadata <file> --root <name>
// --out <file>` writes a pinned crate listing for a Rust binary the app ships
// prebuilt, from a `cargo metadata` document of its release source.

import { LICENSE_POLICY, selectLicense } from "./license-policy.mjs";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { lstat, mkdir, readdir, readFile, realpath, writeFile } from "node:fs/promises";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

export const NOTICES_FILE_NAME = "THIRD_PARTY_NOTICES.txt";
export const PINNED_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../third-party");
const LICENSE_FILE = /^(licen[cs]e|copying|notice|copyright|unlicense)([.\-_].*)?$/iu;
const README_FILE = /^readme([.\-_].*)?$/iu;
const COPYRIGHT_LINE = /\bcopyright\b\s*(\(c\)|©)?\s*\d{4}/iu;
const COMMENT_LEADER = /^[\s/*#;!-]+/u;
const NPM_DEPENDENCY_FIELDS = ["dependencies", "optionalDependencies", "peerDependencies"];
const EXPRESSION_OPERATORS = new Set(["OR", "AND"]);
const SHA256_HEX = /^[0-9a-f]{64}$/u;

function digestOf(content) {
  return createHash("sha256").update(content).digest("hex");
}

async function licenseFiles(directory) {
  const entries = await readdir(directory, { withFileTypes: true });
  const names = entries
    .filter((entry) => entry.isFile() && LICENSE_FILE.test(entry.name))
    .map((entry) => entry.name)
    .sort();
  const files = [];
  for (const name of names) {
    files.push({ name, text: await readFile(join(directory, name), "utf-8") });
  }
  return files;
}

// The copyright lines a package states in its top-level README files and its
// library entry source, as written there.
async function copyrightLines(directory, entrySources) {
  const entries = await readdir(directory, { withFileTypes: true });
  const sources = [
    ...entries
      .filter((entry) => entry.isFile() && README_FILE.test(entry.name))
      .map((entry) => join(directory, entry.name))
      .sort(),
    ...entrySources.filter((path) => existsSync(path)),
  ];
  const lines = [];
  for (const source of sources) {
    for (const line of (await readFile(source, "utf-8")).split("\n")) {
      const stated = line.replace(COMMENT_LEADER, "").trim();
      if (COPYRIGHT_LINE.test(stated) && !lines.includes(stated)) {
        lines.push(stated);
      }
    }
  }
  return lines;
}

// The license and exception identifiers one SPDX expression names. Cargo's
// legacy `/` separator reads as OR.
export function licenseIdentifiers(expression) {
  const tokens = expression.split(/[\s()/]+/u).filter((token) => token !== "");
  const licenses = [];
  const exceptions = [];
  for (let index = 0; index < tokens.length; index += 1) {
    const token = tokens[index];
    if (EXPRESSION_OPERATORS.has(token)) {
      continue;
    }
    if (token === "WITH") {
      index += 1;
      if (tokens[index] !== undefined && !exceptions.includes(tokens[index])) {
        exceptions.push(tokens[index]);
      }
      continue;
    }
    const identifier = token.replace(/\+$/u, "");
    if (!licenses.includes(identifier)) {
      licenses.push(identifier);
    }
  }
  return { licenses, exceptions };
}

function npmDeclaredLicense(entry, manifest) {
  if (typeof entry.license === "string") {
    return entry.license;
  }
  if (typeof manifest.license === "string") {
    return manifest.license;
  }
  if (typeof manifest.license?.type === "string") {
    return manifest.license.type;
  }
  // npm's legacy form: an array of {type, url} objects, read as alternatives.
  const legacy = (Array.isArray(manifest.licenses) ? manifest.licenses : [])
    .map((item) => (typeof item === "string" ? item : item?.type))
    .filter((type) => typeof type === "string" && type !== "");
  return legacy.length === 0 ? null : legacy.join(" OR ");
}

function npmAuthors(manifest) {
  const author = manifest.author;
  if (typeof author === "string") {
    return [author];
  }
  if (typeof author?.name === "string") {
    return [author.email === undefined ? author.name : `${author.name} <${author.email}>`];
  }
  return [];
}

function resolveNpmDependency(packages, fromKey, name) {
  const components = fromKey === "" ? [] : fromKey.split("/");
  for (let length = components.length; length >= 0; length -= 1) {
    const prefix = components.slice(0, length).join("/");
    const candidate = prefix === "" ? `node_modules/${name}` : `${prefix}/node_modules/${name}`;
    const entry = packages[candidate];
    if (entry !== undefined) {
      return entry.link === true ? entry.resolved : candidate;
    }
  }
  return undefined;
}

// Every installed package in the production dependency closure of one npm
// workspace, resolved the way Node resolves it from the lockfile layout.
export async function npmProductionPackages({ repoRoot, lockfile, workspace, installed = true }) {
  const packages = lockfile.packages;
  if (packages?.[workspace] === undefined) {
    throw new Error(`third-party-notices: ${workspace} is not in the npm lockfile`);
  }
  const seen = new Set([workspace]);
  const pending = [workspace];
  const found = [];
  while (pending.length > 0) {
    const key = pending.pop();
    const entry = packages[key];
    for (const field of NPM_DEPENDENCY_FIELDS) {
      for (const name of Object.keys(entry[field] ?? {})) {
        const required =
          field === "dependencies" ||
          (field === "peerDependencies" && entry.peerDependenciesMeta?.[name]?.optional !== true);
        const resolved = resolveNpmDependency(packages, key, name);
        if (resolved === undefined || (installed && !existsSync(join(repoRoot, resolved)))) {
          if (required) {
            throw new Error(`third-party-notices: ${key} needs ${name}, which is not installed`);
          }
          continue;
        }
        if (!seen.has(resolved)) {
          seen.add(resolved);
          pending.push(resolved);
        }
      }
    }
    if (key !== workspace) {
      const directory = join(repoRoot, key);
      const manifest = installed || entry.license === undefined ? JSON.parse(await readFile(join(directory, "package.json"), "utf-8")) : {};
      const files = installed ? await licenseFiles(directory) : [];
      found.push({
        name: manifest.name ?? key.slice(key.lastIndexOf("node_modules/") + "node_modules/".length),
        version: manifest.version ?? entry.version ?? "unknown",
        license: npmDeclaredLicense(entry, manifest),
        source: entry.resolved,
        files,
        authors: files.length === 0 ? npmAuthors(manifest) : [],
        copyright:
          installed && files.length === 0
            ? await copyrightLines(directory, [join(directory, manifest.main ?? "index.js")])
            : [],
      });
    }
  }
  return found;
}

function cargoClosure(metadata, root) {
  const nodes = new Map(metadata.resolve.nodes.map((node) => [node.id, node]));
  const seen = new Set([root]);
  const pending = [root];
  while (pending.length > 0) {
    const node = nodes.get(pending.pop());
    for (const dependency of node.deps) {
      const shipped = dependency.dep_kinds.some((kind) => kind.kind !== "dev");
      if (shipped && !seen.has(dependency.pkg)) {
        seen.add(dependency.pkg);
        pending.push(dependency.pkg);
      }
    }
  }
  return seen;
}

function cargoRoot(metadata, rootName) {
  if (rootName === undefined) {
    return metadata.resolve.root;
  }
  const root = metadata.packages.find((item) => item.name === rootName && item.source === null);
  if (root === undefined) {
    throw new Error(`third-party-notices: ${rootName} is not a workspace package in the cargo metadata`);
  }
  return root.id;
}

// Every registry or git crate reachable from the root crate through normal
// and build dependencies in one `cargo metadata` document.
export async function cargoCrates(metadata, { rootName } = {}) {
  const packages = new Map(metadata.packages.map((item) => [item.id, item]));
  const found = [];
  for (const id of cargoClosure(metadata, cargoRoot(metadata, rootName))) {
    const item = packages.get(id);
    if (item.source === null) {
      continue;
    }
    const directory = dirname(item.manifest_path);
    const files = await licenseFiles(directory);
    if (item.license_file && !files.some((file) => file.name === item.license_file)) {
      files.push({
        name: item.license_file,
        text: await readFile(join(directory, item.license_file), "utf-8"),
      });
    }
    const library = (item.targets ?? []).find((target) =>
      target.kind.some((kind) => kind === "lib" || kind === "proc-macro" || kind.endsWith("lib")),
    );
    found.push({
      name: item.name,
      version: item.version,
      license: item.license,
      source: item.source.startsWith("registry+") ? `https://crates.io/api/v1/crates/${item.name}/${item.version}/download` : item.source,
      files,
      authors: files.length === 0 ? (item.authors ?? []) : [],
      copyright:
        files.length === 0 ? await copyrightLines(directory, library === undefined ? [] : [library.src_path]) : [],
    });
  }
  return found;
}

async function nestedLicenseFiles(directory, base) {
  const files = [];
  for (const entry of (await readdir(directory, { withFileTypes: true })).sort((left, right) =>
    left.name.localeCompare(right.name),
  )) {
    const path = join(directory, entry.name);
    if (entry.isDirectory() && entry.name !== "tests" && entry.name !== "test") {
      files.push(...(await nestedLicenseFiles(path, base)));
    } else if (entry.isFile() && LICENSE_FILE.test(entry.name)) {
      files.push({ name: relative(base, path), text: await readFile(path, "utf-8") });
    }
  }
  return files;
}

// The pinned listing of a prebuilt Rust binary: the binary's own license
// files with the third-party license files embedded in its workspace crates,
// and every registry crate compiled into it. Texts are stored once by digest.
export async function vendorCargoClosure(metadata, rootName) {
  const packages = new Map(metadata.packages.map((item) => [item.id, item]));
  const rootId = cargoRoot(metadata, rootName);
  const root = packages.get(rootId);
  const workspaceRoot = metadata.workspace_root;
  const ownFiles = await licenseFiles(workspaceRoot);
  for (const id of cargoClosure(metadata, rootId)) {
    const item = packages.get(id);
    if (item.source === null) {
      for (const file of await nestedLicenseFiles(dirname(item.manifest_path), workspaceRoot)) {
        if (!ownFiles.some((known) => known.name === file.name)) {
          ownFiles.push(file);
        }
      }
    }
  }
  const texts = {};
  const reference = (file) => {
    const digest = digestOf(file.text);
    texts[digest] = file.text;
    return { name: file.name, sha256: digest };
  };
  const crates = (await cargoCrates(metadata, { rootName })).map((item) => ({
    ...item,
    files: item.files.map(reference),
  }));
  crates.sort((left, right) => `${left.name}@${left.version}`.localeCompare(`${right.name}@${right.version}`));
  return {
    root: { name: root.name, version: root.version, license: root.license, files: ownFiles.map(reference) },
    crates,
    texts,
  };
}

function expandPinnedFiles(files, texts, origin) {
  return files.map((file) => {
    const text = texts[file.sha256];
    if (text === undefined || digestOf(text) !== file.sha256) {
      throw new Error(`third-party-notices: ${origin} lists ${file.name} without its pinned text`);
    }
    return { name: file.name, text };
  });
}

// bin/uv's pinned listing, refused unless it was made for the bundled version.
export async function pinnedCargoBinary(directory, bundledVersion) {
  const source = JSON.parse(await readFile(join(directory, "source.json"), "utf-8"));
  if (source.version !== bundledVersion) {
    throw new Error(
      `third-party-notices: the bundled ${source.component} is ${bundledVersion}, ` +
        `but ${directory} is pinned for ${source.version}`,
    );
  }
  const listing = JSON.parse(await readFile(join(directory, source.listing), "utf-8"));
  return {
    root: { ...listing.root, source: source.sources?.[0]?.url, files: expandPinnedFiles(listing.root.files, listing.texts, directory) },
    crates: listing.crates.map((item) => ({
      ...item,
      source: `https://crates.io/api/v1/crates/${item.name}/${item.version}/download`,
      files: expandPinnedFiles(item.files, listing.texts, directory),
    })),
  };
}

// The libraries a python-build-standalone release links into the bundled
// CPython or ships beside it, refused unless the bundle is that release.
export async function pinnedPythonRuntime(directory, { release, pythonVersion }) {
  const source = JSON.parse(await readFile(join(directory, "source.json"), "utf-8"));
  if (source.release !== release || source.python_version !== pythonVersion) {
    throw new Error(
      `third-party-notices: the bundled CPython is ${pythonVersion} from release ${release}, ` +
        `but ${directory} is pinned for ${source.python_version} from release ${source.release}`,
    );
  }
  const components = [];
  for (const component of source.components) {
    const files = [];
    for (const file of component.files) {
      if (typeof file?.name !== "string" || !SHA256_HEX.test(file?.sha256 ?? "")) {
        throw new Error(
          `third-party-notices: ${directory} lists a ${component.name} file without a name and a sha256 of its bytes`,
        );
      }
      const bytes = await readFile(join(directory, file.name));
      if (digestOf(bytes) !== file.sha256) {
        throw new Error(`third-party-notices: ${join(directory, file.name)} is not the pinned ${component.name} text`);
      }
      files.push({ name: file.name, text: new TextDecoder("utf-8", { fatal: true }).decode(bytes) });
    }
    components.push({ name: component.name, version: component.version, license: component.license, files });
  }
  return components;
}

function metadataHeaders(text) {
  const headers = new Map();
  for (const line of text.split("\n")) {
    if (line.trim() === "") {
      break;
    }
    const separator = line.indexOf(": ");
    if (separator > 0 && !line.startsWith(" ") && !line.startsWith("\t")) {
      const key = line.slice(0, separator);
      headers.set(key, [...(headers.get(key) ?? []), line.slice(separator + 2).trim()]);
    }
  }
  return headers;
}

function safeRelative(path, origin) {
  if (typeof path !== "string" || path === "" || isAbsolute(path) || path.includes("\\") || path.split("/").some((part) => part === ".." || part === "." || part === "")) {
    throw new Error(`third-party-notices: ${origin}: unsafe license path ${path}`);
  }
  return path;
}

export async function readBundleMaterial(root, path, origin) {
  safeRelative(path, origin);
  try {
    const base = await realpath(root);
    const resolved = await realpath(join(root, path));
    if (!resolved.startsWith(`${base}${sep}`)) throw new Error("path escapes its owner");
    const bytes = await readFile(resolved);
    if (bytes.length === 0 || bytes.toString("utf-8").trim() === "") throw new Error("empty material");
    return { bytes, sha256: digestOf(bytes) };
  } catch (error) {
    throw new Error(`third-party-notices: ${origin}: ${path}: ${error.message}`, { cause: error });
  }
}

function recordPaths(text) {
  return text.split("\n").filter(Boolean).map((line) => {
    const match = /^(?:"((?:[^"]|"")*)"|([^,]*)),/u.exec(line);
    if (match === null) throw new Error("third-party-notices: malformed Python RECORD");
    return (match[1] ?? match[2]).replaceAll('""', '"');
  });
}

async function pythonSupplement(directory, name, version, platform) {
  const origin = `${name} ${version}`;
  if (!/^[a-z0-9][a-z0-9._-]*$/iu.test(name)) throw new Error(`third-party-notices: ${origin}: invalid distribution name`);
  const pin = join(directory, name.toLowerCase().replace(/[-_.]+/gu, "-"));
  let source;
  try {
    source = JSON.parse(await readFile(join(pin, "source.json"), "utf-8"));
  } catch (error) {
    throw new Error(`third-party-notices: ${origin}: no pinned license material at ${pin}`, { cause: error });
  }
  if (source.distribution !== name.toLowerCase().replace(/[-_.]+/gu, "-") || source.version !== version || source.platform !== platform || !SHA256_HEX.test(source.source?.sha256 ?? "") || typeof source.source?.url !== "string" || !Array.isArray(source.files) || source.files.length === 0) {
    throw new Error(`third-party-notices: ${origin}: mismatched license material pin at ${pin} for ${platform}`);
  }
  const files = [];
  for (const file of source.files) {
    const material = await readBundleMaterial(pin, file.name, origin);
    if (!SHA256_HEX.test(file.sha256 ?? "") || material.sha256 !== file.sha256) {
      throw new Error(`third-party-notices: ${origin}: changed pinned license material ${file.name}`);
    }
    files.push({ name: file.name, ...material });
  }
  return files;
}

// Installed declarations are mandatory. RECORD owns legacy files; exact-version
// upstream pins supply only material genuinely absent from an installed artifact.
export async function pythonDistributions(sitePackages, { supplements = join(PINNED_ROOT, "python-distributions"), platform = "macos-arm64" } = {}) {
  const found = [];
  const entries = (await readdir(sitePackages)).filter((name) => name.endsWith(".dist-info")).sort();
  for (const distInfo of entries) {
    const metadata = await readFile(join(sitePackages, distInfo, "METADATA"), "utf-8");
    const headers = metadataHeaders(metadata);
    const name = headers.get("Name")?.[0] ?? distInfo;
    const version = headers.get("Version")?.[0] ?? "unknown";
    const origin = `${name} ${version}`;
    const license = headers.get("License-Expression")?.[0] ?? headers.get("License")?.[0] ?? headers.get("Classifier")?.filter((value) => value.startsWith("License ::")).join("; ") ?? null;
    const recordPath = join(sitePackages, distInfo, "RECORD");
    const record = existsSync(recordPath) ? await readFile(recordPath, "utf-8") : "";
    const declared = headers.get("License-File") ?? [];
    const files = [];
    for (const file of declared) {
      safeRelative(file, origin);
      const path = [`licenses/${file}`, file].find((candidate) => existsSync(join(sitePackages, distInfo, candidate)));
      if (path === undefined) throw new Error(`third-party-notices: ${origin}: missing declared license ${file}`);
      const material = await readBundleMaterial(join(sitePackages, distInfo), path, origin);
      files.push({ name: file, path: `${distInfo}/${path}`, ...material });
    }
    // Keep every RECORD-owned notice as well as declared files, including
    // native components nested below a license directory.
    for (const path of recordPaths(record)) {
      const document = LICENSE_FILE.test(basename(path)) && !/\.(?:[cm]?[jt]sx?|py[coi]?|rs|[ch](?:pp)?|so|dylib|dll)$/iu.test(path);
      if ((!document && !path.startsWith(`${distInfo}/licenses/`)) || files.some((file) => file.path === path)) continue;
      const material = await readBundleMaterial(sitePackages, path, origin);
      files.push({ name: path, path, ...material });
    }
    const supplement = files.length === 0;
    if (supplement) {
      for (const file of await pythonSupplement(supplements, name, version, platform)) {
        files.push({ ...file, path: `${distInfo}/licenses/perdura-supplement/${file.name}` });
      }
    }
    const identityFiles = [{ path: `${distInfo}/METADATA`, sha256: digestOf(metadata) }];
    if (record !== "") identityFiles.push({ path: `${distInfo}/RECORD`, sha256: digestOf(record) });
    found.push({ name, version, identityFiles, license: license === "" ? null : license, kept: files.map((file) => file.path), files, supplement, metadataSha256: digestOf(metadata), recordSha256: digestOf(record) });
  }
  return found;
}

// The pinned SPDX License List texts by identifier.
export async function pinnedSpdxTexts(directory) {
  const source = JSON.parse(await readFile(join(directory, "source.json"), "utf-8"));
  const texts = new Map();
  for (const [identifier, file] of Object.entries(source.texts)) {
    const text = await readFile(join(directory, file.name), "utf-8");
    if (digestOf(text) !== file.sha256) {
      throw new Error(`third-party-notices: ${join(directory, file.name)} is not the pinned ${identifier} text`);
    }
    texts.set(identifier, text);
  }
  return { version: source.version, texts };
}

// Preserve upstream material and add the complete text of a selected branch.
// Standard texts supplement attribution; they never replace native notices.
export function withStandardTexts(items, spdx) {
  return items.map((item) => {
    const selected = selectLicense(item);
    if (selected.files.length > 0 && !selected.hasAlternatives) return selected;
    const { licenses, exceptions } = licenseIdentifiers(selected.selectedLicense);
    const files = [...selected.files];
    for (const identifier of [...licenses, ...exceptions]) {
      const text = spdx.texts.get(identifier);
      if (text === undefined) throw new Error(`third-party-notices: ${item.name} ${item.version}: ${identifier} has no pinned SPDX text`);
      if (!files.some((file) => file.text === text)) files.push({ name: `${identifier} (SPDX License List ${spdx.version})`, text });
    }
    return { ...selected, files, standard: item.files.length === 0 };
  });
}

export function withPythonLicenseChoices(distributions, metadata, spdx) {
  return distributions.map((item) => {
    const name = item.name.toLowerCase().replace(/[-_.]+/gu, "-");
    if (metadata.members.includes(name)) return { ...item, ...selectLicense({ ...item, license: "Apache-2.0" }) };
    const pins = metadata.packages.filter((row) => row.name === name && row.version === item.version);
    if (pins.length !== 1) throw new Error(`third-party-notices: ${item.name} ${item.version}: missing exact-version Python license metadata`);
    const pin = pins[0];
    const selected = selectLicense({ ...item, ecosystem: "python", license: pin.license });
    const { licenses, exceptions } = licenseIdentifiers(selected.selectedLicense);
    const selectedTexts = [...licenses, ...exceptions].filter((id) => LICENSE_POLICY.licenses[id]?.standardText !== false).map((id) => {
      const text = spdx.texts.get(id);
      if (text === undefined) throw new Error(`third-party-notices: ${item.name} ${item.version}: ${id} has no pinned SPDX text`);
      return { name: `${id} (SPDX License List ${spdx.version})`, text };
    });
    return { ...selected, license: item.license, source: pin.source, selectedTexts };
  });
}

function renderLicenseChoice(lines, item) {
  if (item.selectedLicense !== undefined) lines.push(`Selected license: ${item.selectedLicense}`);
  if (item.sourceAvailability && !item.source) throw new Error(`third-party-notices: ${item.name} ${item.version}: source location required for ${item.selectedLicense}`);
  if (item.source) lines.push(`Source: ${item.source}`);
}

function renderLicensed(lines, title, items, printed) {
  lines.push("", "=".repeat(78), title, "=".repeat(78));
  for (const item of [...items].sort((left, right) =>
    `${left.name}@${left.version}`.localeCompare(`${right.name}@${right.version}`),
  )) {
    if (item.files.length === 0) {
      throw new Error(`third-party-notices: ${item.name} ${item.version} has no license text`);
    }
    lines.push("", `--- ${item.name} ${item.version}`, `License: ${item.license ?? "not declared"}`);
    renderLicenseChoice(lines, item);
    if (item.standard === true) {
      lines.push("The package ships no license file; the standard text of the selected license follows.");
      for (const statement of item.copyright ?? []) {
        lines.push(statement);
      }
      if ((item.authors ?? []).length > 0) {
        lines.push(`Authors named in its metadata: ${item.authors.join(", ")}`);
      }
    }
    for (const file of item.files) {
      const digest = digestOf(file.text);
      const first = printed.get(digest);
      if (first !== undefined) {
        lines.push(`${file.name}: the same text as ${first} above.`);
        continue;
      }
      printed.set(digest, `${item.name} ${item.version} ${file.name}`);
      lines.push(`${file.name}:`, "", file.text.trimEnd(), "");
    }
  }
}

const DASHBOARD_SECTION = "Dashboard (npm packages bundled into the user interface, including its fonts)";

function noticeHeader(product, distributed) {
  return [
    `Third-party notices for ${product}`,
    "",
    `${distributed} redistributes the third-party software listed below.`,
    "Each entry names the package, its version, its declared license, and the",
    "license and notice text that applies to it.",
  ];
}

// The notices of the built Dashboard alone, which the Python Runtime package
// ships as static assets: its npm production packages, fonts and icons included.
export function renderDashboardNotices({ product, npmPackages }) {
  const lines = noticeHeader(product, "This Dashboard build");
  renderLicensed(lines, DASHBOARD_SECTION, npmPackages, new Map());
  return `${lines.join("\n")}\n`;
}

export function renderNotices({ product, npmPackages, crates, python, uv, ispdb }) {
  const printed = new Map();
  const lines = noticeHeader(product, "This application");
  renderLicensed(lines, DASHBOARD_SECTION, npmPackages, printed);
  renderLicensed(lines, "Desktop shell (Rust crates compiled into the application)", crates, printed);
  renderLicensed(
    lines,
    `Python runtime (libraries linked into or shipped with the CPython interpreter in ${python.interpreterPath})`,
    python.components,
    printed,
  );
  lines.push("", "=".repeat(78), "Bundled Python distributions", "=".repeat(78), "");
  lines.push(
    `The Python interpreter is CPython; its license is in ${python.interpreterLicense}.`,
    "Each Python distribution below keeps its license material under",
    `${python.sitePackages}.`,
  );
  for (const distribution of python.distributions) {
    if (distribution.files.length === 0 || distribution.files.some((file) => file.bytes.length === 0)) {
      throw new Error(`third-party-notices: ${distribution.name} ${distribution.version}: no license material`);
    }
    lines.push(
      "",
      `--- ${distribution.name} ${distribution.version}`,
      `License: ${distribution.license ?? "not declared"}`,
      `License files: ${distribution.kept.join(", ")}`,
      `Installed METADATA SHA-256: ${distribution.metadataSha256}`,
      `Installed RECORD SHA-256: ${distribution.recordSha256}`,
    );
    renderLicenseChoice(lines, distribution);
    if (distribution.selectedTexts?.length) renderLicensed(lines, `Selected license texts for ${distribution.name} ${distribution.version}`, [{ ...distribution, files: distribution.selectedTexts }], printed);
  }
  if (ispdb) {
    lines.push(
      "", "--- Thunderbird ISPDB snapshot",
      `Revision: ${ispdb.commit}`,
      `License: ${ispdb.license} (${ispdb.license_url})`,
      `Source: ${ispdb.source_url}`,
      `Bundled data: ${ispdb.path}`,
      ispdb.attribution,
    );
  }
  renderLicensed(lines, `${uv.path} (the ${uv.root.name} binary)`, [uv.root], printed);
  renderLicensed(lines, `Rust crates compiled into ${uv.path}`, uv.crates, printed);
  return `${lines.join("\n")}\n`;
}

async function writeSupplement(appPath, path, bytes, origin) {
  safeRelative(path, origin);
  const base = await realpath(appPath);
  const destination = join(base, path);
  let ancestor = dirname(destination);
  while (true) {
    try { await lstat(ancestor); break; }
    catch (error) {
      if (error.code !== "ENOENT") throw error;
      ancestor = dirname(ancestor);
    }
  }
  const resolved = await realpath(ancestor);
  if (resolved !== base && !resolved.startsWith(`${base}${sep}`)) {
    throw new Error(`third-party-notices: ${origin}: ${path} escapes the app`);
  }
  let existing;
  try { existing = await lstat(destination); }
  catch (error) { if (error.code !== "ENOENT") throw error; }
  if (existing?.isSymbolicLink()) throw new Error(`third-party-notices: ${origin}: unsafe supplement link ${path}`);
  await mkdir(dirname(destination), { recursive: true });
  await writeFile(destination, bytes);
}

export async function writeAppLicenseMaterial(appPath, model, licenseBytes) {
  const groups = [model.npmPackages, model.crates, model.python.components, model.python.distributions, [model.uv.root], model.uv.crates];
  if (groups.some((items) => items.length === 0) || licenseBytes.length === 0) {
    throw new Error("third-party-notices: all six component inventories and product LICENSE must be nonempty");
  }
  const notices = renderNotices(model);
  const resources = join(appPath, "Contents/Resources");
  await mkdir(resources, { recursive: true });
  await writeFile(join(resources, "LICENSE"), licenseBytes);
  await writeFile(join(resources, NOTICES_FILE_NAME), notices);
  const files = [];
  for (const distribution of model.python.distributions) {
    for (const file of distribution.identityFiles) {
      files.push({ path: `${model.python.sitePackages}/${file.path}`, sha256: file.sha256, origin: `${distribution.name} ${distribution.version}` });
    }
    for (const file of distribution.files) {
      const path = `${model.python.sitePackages}/${file.path}`;
      safeRelative(path, `${distribution.name} ${distribution.version}`);
      if (distribution.supplement) {
        await writeSupplement(appPath, path, file.bytes, `${distribution.name} ${distribution.version}`);
      }
      files.push({ path, sha256: digestOf(file.bytes), origin: `${distribution.name} ${distribution.version}` });
    }
  }
  if (model.ispdb) {
    files.push({ path: model.ispdb.path, sha256: model.ispdb.sha256, origin: "Thunderbird ISPDB" });
  }
  const interpreter = await readBundleMaterial(appPath, model.python.interpreterLicense, "CPython");
  files.push({ path: model.python.interpreterLicense, sha256: interpreter.sha256, origin: "CPython" });
  const expected = {
    licenseSha256: digestOf(licenseBytes), noticesSha256: digestOf(notices), files,
    groups: groups.map((items) => items.map((item) => `${item.name} ${item.version}`)),
  };
  await verifyAppLicenseMaterial(appPath, expected);
  return expected;
}

// Expectations come from the complete pre-image collector, never the mounted
// image. Exact notice bytes bind inline texts and all component memberships.
export async function verifyAppLicenseMaterial(appPath, expected) {
  if (expected.groups.length !== 6 || expected.groups.some((items) => items.length === 0)) {
    throw new Error("third-party-notices: incomplete expected component inventory");
  }
  for (const file of [
    { path: "Contents/Resources/LICENSE", sha256: expected.licenseSha256, origin: "Perdura" },
    { path: `Contents/Resources/${NOTICES_FILE_NAME}`, sha256: expected.noticesSha256, origin: "notices" },
    ...expected.files,
  ]) {
    const material = await readBundleMaterial(appPath, file.path, file.origin);
    if (material.sha256 !== file.sha256) throw new Error(`third-party-notices: ${file.origin}: changed ${file.path}`);
  }
  return { groups: expected.groups.map((items) => items.length), references: expected.files.length, noticesSha256: expected.noticesSha256 };
}

async function main(argv) {
  const [command, ...rest] = argv;
  const options = {};
  for (let index = 0; index < rest.length; index += 2) {
    options[rest[index].replace(/^--/u, "")] = rest[index + 1];
  }
  if (command !== "vendor-cargo" || !options.metadata || !options.root || !options.out) {
    throw new Error("usage: third-party-notices.mjs vendor-cargo --metadata <file> --root <name> --out <file>");
  }
  const metadata = JSON.parse(await readFile(options.metadata, "utf-8"));
  const listing = await vendorCargoClosure(metadata, options.root);
  await writeFile(options.out, `${JSON.stringify(listing, null, 1)}\n`);
  process.stderr.write(`wrote ${options.out}: ${listing.crates.length} crates\n`);
}

if (process.argv[1] !== undefined && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await main(process.argv.slice(2));
}
