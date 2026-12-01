import fs from "node:fs/promises";
import path from "node:path";
import { build } from "vite";
const app = path.resolve(import.meta.dirname, "..");
const output = path.resolve(process.argv[2] ?? path.join(app, "../../demos/component-fixture"));
async function buildFixture(directory, catalog) {
  const title = catalog ? "Perdura · 布局组件对照" : "Perdura · v14 component demo";
  await build({
    configFile: path.join(app, "vite.fixture.config.ts"),
    mode: "fixture",
    build: {
      outDir: directory,
      ...(catalog ? { lib: { entry: path.join(app, "fixtures/catalog.tsx") } } : {}),
    },
  });
  const files = await fs.readdir(directory);
  const script = await fs.readFile(path.join(directory, "fixture.js"), "utf8");
  const styles = (await Promise.all(files.filter(file => file.endsWith(".css")).map(file => fs.readFile(path.join(directory, file), "utf8")))).join("\n");
  await fs.writeFile(path.join(directory, "index.html"), `<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title><style>${styles}</style><div id="root"></div><script>${script.replaceAll("</script", "<\\/script")}</script></html>`);
  await Promise.all(files.filter(file => /\.(js|css)$/.test(file)).map(file => fs.unlink(path.join(directory, file))));
}
const catalogOnly = process.argv[3] === "--catalog";
await buildFixture(output, catalogOnly);
if (!catalogOnly) await buildFixture(path.join(output, "catalog"), true);
console.log(`Standalone component fixture written to ${output}`);
