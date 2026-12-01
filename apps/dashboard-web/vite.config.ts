import { readFile, writeFile } from "node:fs/promises";
import { brotliCompressSync, gzipSync, constants } from "node:zlib";
import { resolve } from "node:path";
import { dashboardContractIdentity } from "./scripts/dashboard-contract.mjs";
import react from "@vitejs/plugin-react";
import { defineConfig, type ProxyOptions } from "vite";
import { dashboardOutputDir } from "./scripts/dashboard-output.mjs";
import {
  dashboardAssetBase,
  proxiedRequestOrigin,
  rewriteDashboardEntryRequest,
} from "./scripts/dashboard-routing.mjs";

const apiTarget = process.env.VITE_PERDURA_API_TARGET ?? "http://127.0.0.1:8420";
const configuredAssetBase =
  process.env.VITE_PERDURA_DASHBOARD_ASSET_BASE?.trim() || dashboardAssetBase;
const dashboardAssetsDir =
  process.env.VITE_PERDURA_DASHBOARD_ASSETS_DIR?.trim() || "assets";

function apiProxy(): ProxyOptions {
  return {
    target: apiTarget,
    changeOrigin: true,
    configure: (proxy) => {
      proxy.on("proxyReq", (proxyRequest, request) => {
        const origin = proxiedRequestOrigin(request.headers.origin, request.headers.host, apiTarget);
        if (origin !== undefined) proxyRequest.setHeader("origin", origin);
      });
    },
  };
}

export default defineConfig(() => {
  return {
    base: configuredAssetBase,
    define: { "import.meta.env.VITE_PERDURA_DASHBOARD_CONTRACT_IDENTITY": JSON.stringify(dashboardContractIdentity) },
    plugins: [
      react(),
      {
        name: "perdura-dashboard-contract",
        generateBundle() {
          this.emitFile({ type: "asset", fileName: "contract-identity", source: dashboardContractIdentity });
        },
        writeBundle() {
          console.info("Dashboard built. Restart any running Perdura Host before using these assets, then reload or update its clients.");
        },
      },
      {
        name: "perdura-precompressed-assets",
        async writeBundle(options, bundle) {
          if (options.dir === undefined) throw new Error("Dashboard asset output directory is required");
          for (const output of Object.values(bundle)) {
            if (!output.fileName.startsWith(`${dashboardAssetsDir}/`)) continue;
            const path = resolve(options.dir, output.fileName);
            const bytes = await readFile(path);
            await writeFile(`${path}.br`, brotliCompressSync(bytes, { params: { [constants.BROTLI_PARAM_QUALITY]: 11 } }));
            await writeFile(`${path}.gz`, gzipSync(bytes, { level: 9 }));
          }
        },
      },
      {
        name: "perdura-dashboard-entry-rewrite",
        configureServer(server) {
          server.middlewares.use((req, _res, next) => {
            const requestUrl = req.url;
            if (requestUrl === undefined) {
              next();
              return;
            }
            const rewrittenUrl = rewriteDashboardEntryRequest(requestUrl);
            if (rewrittenUrl !== undefined) {
              req.url = rewrittenUrl;
            }
            next();
          });
        },
      },
    ],
    resolve: {
      alias: {
        "@": resolve(import.meta.dirname, "src"),
        // @dagrejs/dagre's ESM artifact contains a runtime `require` shim for
        // graphlib, which is not browser-safe after Rolldown emits the bundle.
        // Resolve the package's CommonJS entry so Vite's CommonJS transform
        // materializes graphlib into the browser bundle.
        "@dagrejs/dagre": resolve(
          import.meta.dirname,
          "node_modules/@dagrejs/dagre/dist/dagre.cjs.js",
        ),
      },
    },
    server: {
      proxy: {
        "^/dashboard/(?!app(?:[/?]|$)|ui(?:[?]|$)|v3(?:[/?]|$)).*": apiProxy(),
        "/api": apiProxy(),
        "/ui-api": apiProxy(),
        "/bridge": apiProxy(),
      },
    },
    build: {
      outDir: dashboardOutputDir,
      assetsDir: dashboardAssetsDir,
      emptyOutDir: true,
    },
  };
});
