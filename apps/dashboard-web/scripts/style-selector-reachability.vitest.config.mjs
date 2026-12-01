import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// A standalone Vitest config, not a merge of ../vite.config.ts.
//
// check-style-reachability.mjs runs the reachability capture as a separate
// `vitest run --config` invocation so it can attach
// style-selector-reachability.setup.mjs (see that file) without editing
// vite.config.ts, package.json's `test` script, or anything else outside
// this task's scripts/-only boundary. vite.config.ts's own resolve.alias is
// duplicated below rather than imported: it is exported as a function of
// `command`/env, not a plain object `mergeConfig` can combine, and this
// runner only needs the two aliases below (the `@` app alias and dagre's CJS
// redirect) — every test file this reachability run loads already passes
// under the real config, so a drift here would show up immediately as an
// import failure, not a silent gap.
const dashboardRoot = fileURLToPath(new URL("..", import.meta.url));

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": resolve(dashboardRoot, "src"),
      "@dagrejs/dagre": resolve(dashboardRoot, "node_modules/@dagrejs/dagre/dist/dagre.cjs.js"),
    },
  },
  test: {
    setupFiles: [fileURLToPath(new URL("./style-selector-reachability.setup.mjs", import.meta.url))],
  },
});
