import { resolve } from "node:path";
import { dashboardContractIdentity } from "./scripts/dashboard-contract.mjs";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// This independent entry is never imported by the production Vite configuration.
export default defineConfig({
  root: resolve(import.meta.dirname, "fixtures"),
  plugins: [react(), { name: "fixture-runtime", enforce: "pre", resolveId(source, importer) { if (source === "./runtimeServices" && importer?.includes("/src/app/")) return resolve(import.meta.dirname, "fixtures/runtimeServices.ts"); } }],
  define: { "import.meta.env.VITE_PERDURA_DASHBOARD_CONTRACT_IDENTITY": JSON.stringify(dashboardContractIdentity), "process.env.NODE_ENV": JSON.stringify("production") },
  resolve: { alias: [
    { find: "@/app/runtimeServices", replacement: resolve(import.meta.dirname, "fixtures/runtimeServices.ts") },
    { find: "@", replacement: resolve(import.meta.dirname, "src") },
    { find: "@dagrejs/dagre", replacement: resolve(import.meta.dirname, "node_modules/@dagrejs/dagre/dist/dagre.cjs.js") },
  ] },
  build: {
    outDir: resolve(import.meta.dirname, "../../demos/component-fixture"),
    emptyOutDir: true,
    cssCodeSplit: false,
    lib: { entry: resolve(import.meta.dirname, "fixtures/main.tsx"), name: "PerduraFixture", formats: ["iife"], fileName: () => "fixture.js" },
  },
});
