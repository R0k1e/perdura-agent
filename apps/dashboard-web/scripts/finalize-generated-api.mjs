import { readFile, readdir, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";

const generatedRootUrl = new URL("../src/generated/", import.meta.url);
const generatedRootPath = fileURLToPath(generatedRootUrl);
const generatedFiles = await readdir(generatedRootPath, { recursive: true });

function narrowStringLiterals(line) {
  return line.replaceAll(
    /'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`/g,
    (literal, offset) => /^\s+as\s+const\b/.test(line.slice(offset + literal.length))
      ? literal
      : `${literal} as const`,
  );
}

for (const relativePath of generatedFiles) {
  if (!relativePath.endsWith(".ts")) {
    continue;
  }
  const fileUrl = new URL(relativePath, generatedRootUrl);
  const filePath = fileURLToPath(fileUrl);
  const source = await readFile(filePath, { encoding: "utf8" });
  const finalized = source
    // OpenAPI epoch nanoseconds are integer observations, not JS-safe identities.
    // Zod 4's int() adds a safe-integer bound absent from that wire contract.
    .replaceAll(/("(?:start_ns|end_ns)": )zod\.int\(\)/g, "$1zod.number().refine(Number.isInteger)")
    .replaceAll(/^(export const \w+Default = );$/gm, "$1{};")
    .replaceAll(
      /^(export const \w*Secret\w*Default = .*;)$/gm,
      "$1 // pragma: allowlist secret",
    )
    // A string inside a generated default object is the enum member it names,
    // not an arbitrary string. Without this the inferred type is `string` and
    // the default is rejected by the schema field it was generated for --
    // orval emits the literal but nothing narrows it. Applied to the strings
    // rather than to the object, because `as const` on the whole literal would
    // also freeze its arrays and make them unassignable to the array fields
    // they are the default for.
    .replaceAll(
      /^(export const \w+Default = \{.*\};)$/gm,
      narrowStringLiterals,
    )
    // Enum array defaults also need narrow elements, while the array itself
    // remains mutable to match Zod's input type.
    .replaceAll(
      /^(export const \w+Default = \[[^\[\]{}]*\];)$/gm,
      narrowStringLiterals,
    );
  await writeFile(filePath, finalized, { encoding: "utf8" });
}

const generatedClients = [
  new URL("../src/generated/public/client.ts", import.meta.url),
  new URL("../src/generated/ui/client.ts", import.meta.url),
  new URL("../src/generated/bridge/client.ts", import.meta.url),
];

const querySerializerImport =
  "import { serializeQueryParams } from '../../infra/platform/queryParams';\n";

for (const clientUrl of generatedClients) {
  const clientPath = fileURLToPath(clientUrl);
  const source = await readFile(clientPath, { encoding: "utf8" });
  const parsedSchemas = new Set(
    [...source.matchAll(/\? ([A-Z][A-Za-z0-9_]*)\.parse\(parsedBody\)/g)].map(
      (match) => match[1],
    ),
  );
  let finalized = source;
  for (const schemaName of parsedSchemas) {
    finalized = finalized.replaceAll(
      `Promise<${schemaName}>`,
      `Promise<ReturnType<typeof ${schemaName}.parse>>`,
    );
  }
  if (!finalized.includes("serializeQueryParams(params)")) {
    finalized = finalized.replace(querySerializerImport, "");
  }
  await writeFile(clientPath, finalized, { encoding: "utf8" });
}


export const localLaunchContracts = Object.freeze({
  "$entrypoint": Object.freeze({ effect: "data_only", reason: "Rewrites already generated TypeScript client output to match the repository runtime contract; it only reads and writes generated files and starts no installer." }),
});
