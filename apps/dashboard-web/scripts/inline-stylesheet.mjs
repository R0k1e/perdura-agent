import { readFileSync } from "node:fs";
import { basename, dirname, resolve } from "node:path";

const imports = /@import\s+"([^"]+)"\s*(?:layer\(([\w-]+(?:\.[\w-]+)*)\))?\s*;/g;

export function inlineStylesheet(path) {
  return inlineImports(path, basename(path) === "plugin-index.css");
}

function inlineImports(path, pluginTheme) {
  const source = readFileSync(path, "utf8");
  const styles = pluginTheme ? source.split("\n/* Dashboard component selectors */", 1)[0] : source;
  return styles.replace(imports, (_whole, name, layer) => {
    const contents = inlineImports(resolve(dirname(path), name), pluginTheme);
    return layer ? `@layer ${layer} {\n${contents}\n}` : contents;
  });
}
