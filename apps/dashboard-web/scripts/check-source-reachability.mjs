import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import ts from "typescript";

const PROJECT_ROOT = process.cwd();
const SOURCE_ROOT = path.join(PROJECT_ROOT, "src");
const ENTRY_FILE = path.join(SOURCE_ROOT, "app", "bootstrap.tsx");
const PRODUCTION_EXTENSIONS = new Set([".ts", ".tsx"]);

function normalizedPath(filePath) {
  return path.normalize(path.resolve(filePath));
}

function relativeSourcePath(filePath) {
  return path.relative(SOURCE_ROOT, filePath).split(path.sep).join("/");
}

function isGeneratedSource(filePath) {
  return relativeSourcePath(filePath).startsWith("generated/");
}

function isTestSource(filePath) {
  const relativePath = relativeSourcePath(filePath);
  return (
    /(?:^|\/)__tests__\//u.test(relativePath) ||
    /\.(?:spec|test)\.tsx?$/u.test(relativePath) ||
    /(?:^|\/)test(?:Setup|Utils?)\.tsx?$/u.test(relativePath)
  );
}

function isAmbientDeclaration(filePath) {
  return filePath.endsWith(".d.ts");
}

function isProductionSource(filePath) {
  const extension = path.extname(filePath);
  return (
    PRODUCTION_EXTENSIONS.has(extension) &&
    !isAmbientDeclaration(filePath) &&
    !isGeneratedSource(filePath) &&
    !isTestSource(filePath)
  );
}

function isTraversableSource(filePath) {
  const extension = path.extname(filePath);
  return (
    PRODUCTION_EXTENSIONS.has(extension) &&
    !isAmbientDeclaration(filePath) &&
    !isTestSource(filePath)
  );
}

function collectProductionSources(directory) {
  const sources = new Set();
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      for (const sourcePath of collectProductionSources(entryPath)) {
        sources.add(sourcePath);
      }
      continue;
    }
    const resolvedPath = normalizedPath(entryPath);
    if (isProductionSource(resolvedPath)) {
      sources.add(resolvedPath);
    }
  }
  return sources;
}

function readCompilerOptions() {
  const configPath = ts.findConfigFile(PROJECT_ROOT, ts.sys.fileExists, "tsconfig.json");
  if (configPath === undefined) {
    throw new Error(`check-source-reachability: tsconfig.json not found below ${PROJECT_ROOT}`);
  }
  const configResult = ts.readConfigFile(configPath, ts.sys.readFile);
  if (configResult.error !== undefined) {
    throw new Error(ts.flattenDiagnosticMessageText(configResult.error.messageText, "\n"));
  }
  return ts.parseJsonConfigFileContent(
    configResult.config,
    ts.sys,
    path.dirname(configPath),
  ).options;
}

function moduleSpecifiers(sourceFile) {
  const specifiers = [];
  function visit(node) {
    if (
      (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) &&
      node.moduleSpecifier !== undefined &&
      ts.isStringLiteralLike(node.moduleSpecifier)
    ) {
      specifiers.push(node.moduleSpecifier.text);
    }
    if (
      ts.isCallExpression(node) &&
      node.expression.kind === ts.SyntaxKind.ImportKeyword &&
      node.arguments.length === 1 &&
      ts.isStringLiteralLike(node.arguments[0])
    ) {
      specifiers.push(node.arguments[0].text);
    }
    ts.forEachChild(node, visit);
  }
  visit(sourceFile);
  return specifiers;
}

function resolveSourceImport(specifier, importer, compilerOptions) {
  const resolution = ts.resolveModuleName(
    specifier,
    importer,
    compilerOptions,
    ts.sys,
  ).resolvedModule;
  if (resolution === undefined) {
    return null;
  }
  const resolvedPath = normalizedPath(resolution.resolvedFileName);
  if (!resolvedPath.startsWith(`${SOURCE_ROOT}${path.sep}`)) {
    return null;
  }
  return resolvedPath;
}

function reachableProductionSources(entryFile, compilerOptions) {
  const reachable = new Set();
  const visited = new Set();
  const pending = [normalizedPath(entryFile)];
  while (pending.length > 0) {
    const current = pending.pop();
    if (current === undefined || visited.has(current) || !isTraversableSource(current)) {
      continue;
    }
    visited.add(current);
    if (isProductionSource(current)) {
      reachable.add(current);
    }
    const sourceText = fs.readFileSync(current, "utf8");
    const sourceFile = ts.createSourceFile(
      current,
      sourceText,
      ts.ScriptTarget.Latest,
      true,
      current.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
    );
    for (const specifier of moduleSpecifiers(sourceFile)) {
      const importedSource = resolveSourceImport(specifier, current, compilerOptions);
      if (importedSource !== null && isTraversableSource(importedSource)) {
        pending.push(importedSource);
      }
    }
  }
  return reachable;
}

function main() {
  if (!fs.existsSync(ENTRY_FILE)) {
    throw new Error(`check-source-reachability: production entry is missing: ${ENTRY_FILE}`);
  }
  const productionSources = collectProductionSources(SOURCE_ROOT);
  const compilerOptions = readCompilerOptions();
  const reachableSources = reachableProductionSources(ENTRY_FILE, compilerOptions);
  const unreachableSources = [...productionSources]
    .filter((sourcePath) => !reachableSources.has(sourcePath))
    .sort((left, right) => left.localeCompare(right));
  if (unreachableSources.length === 0) {
    process.stdout.write(
      `Source reachability passed: ${reachableSources.size} production modules reachable from src/app/bootstrap.tsx.\n`,
    );
    return;
  }
  process.stderr.write(
    `Source reachability failed: ${unreachableSources.length} production module(s) are unreachable from src/app/bootstrap.tsx:\n`,
  );
  for (const sourcePath of unreachableSources) {
    process.stderr.write(`- unreachable production module: src/${relativeSourcePath(sourcePath)}\n`);
  }
  process.exitCode = 1;
}

main();


export const localLaunchContracts = Object.freeze({
  "main": Object.freeze({ effect: "data_only", reason: "Reads TypeScript source and builds an import reachability graph through the already installed TypeScript parser; no build, package manager or network action is started." }),
});
