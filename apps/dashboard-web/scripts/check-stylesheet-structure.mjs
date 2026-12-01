import { readdirSync, readFileSync } from "node:fs";
import { join, sep } from "node:path";
import { fileURLToPath } from "node:url";
import postcss from "postcss";

const source = fileURLToPath(new URL("../src/", import.meta.url));
const foundation = new Map(["reset", "tokens", "layout", "text"].map(layer => [`${layer}.css`, layer]));
const pluginStyles = new Set(["plugin-index.css", "plugin-layout.css"]);
const componentLayers = new Set(["primitives", "shell", "surfaces", "dashboard-layout"]);
const entry = "styles/index.css";
const violations = [];
const registered = new Set();
const declarations = new Map();

function owningLayer(file, layer) {
  if (foundation.has(file)) return layer === foundation.get(file);
  if (file === "capsules.css" || /^domains\/[\w-]+\.css$/.test(file)) return layer === "components.surfaces";
  return /^components\/[\w-]+\.css$/.test(file) &&
    layer.startsWith("components.") &&
    componentLayers.has(layer.slice("components.".length));
}

function stylesheet(file) {
  return postcss.parse(readFileSync(join(source, file), "utf8"), { from: file });
}

const manifest = stylesheet(entry);
for (const node of manifest.nodes) {
  if (node.type === "comment") continue;
  if (node.type === "atrule" && !node.nodes && ["layer", "import"].includes(node.name)) continue;
  violations.push(`${entry}:${node.source.start.line} move declarations into their owning stylesheet`);
}
manifest.walkAtRules("import", rule => {
  const match = /^"\.\/([\w/.-]+\.css)"\s+layer\(([\w.-]+)\)$/.exec(rule.params);
  if (match === null || !owningLayer(match[1], match[2])) {
    violations.push(`${entry}:${rule.source.start.line} stylesheet import has no owning layer`);
    return;
  }
  const file = `styles/${match[1]}`;
  if (registered.has(file)) violations.push(`${entry}:${rule.source.start.line} registers ${file} twice`);
  registered.add(file);
});

for (const file of foundation.keys()) {
  if (!registered.has(`styles/${file}`)) violations.push(`${entry} is missing the ${file} import`);
}

const files = new Set(readdirSync(source, { recursive: true })
  .filter(file => file.endsWith(".css"))
  .map(file => file.split(sep).join("/")));
for (const file of registered) {
  if (!files.has(file)) violations.push(`${entry} imports missing stylesheet ${file}`);
}

for (const file of [...files].sort()) {
  if (file.startsWith("vendor/web-awesome/") || file.startsWith("plugin-ui/") ||
      (file.startsWith("styles/") && pluginStyles.has(file.slice("styles/".length)))) continue;
  if (file !== entry && !registered.has(file)) violations.push(`${file} has no registered stylesheet owner`);

  stylesheet(file).walkRules(rule => {
    const block = rule.nodes.filter(node => node.type === "decl");
    if (block.length < 3) return;
    const fingerprint = JSON.stringify(block.map(({ prop, value, important }) =>
      JSON.stringify([prop, value, Boolean(important)])).sort());
    const location = `${file}:${rule.source.start.line} (${rule.selectors.join(", ")})`;
    const first = declarations.get(fingerprint);
    if (first === undefined) declarations.set(fingerprint, location);
    else violations.push(`${location} repeats the declaration block in ${first}`);
  });
}

if (violations.length > 0) {
  console.error(violations.join("\n"));
  process.exitCode = 1;
} else {
  console.log(`Dashboard stylesheet structure verified (${registered.size} authored imports)`);
}

export const localLaunchContracts = Object.freeze({
  $entrypoint: Object.freeze({
    effect: "data_only",
    reason: "Reads the Dashboard stylesheet manifest and source CSS and reports ownership and repeated declarations.",
  }),
});
