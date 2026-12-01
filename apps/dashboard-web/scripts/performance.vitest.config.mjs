import { defineConfig, mergeConfig } from "vitest/config";
import dashboardConfig from "../vite.config.ts";

export default defineConfig((env) => mergeConfig(dashboardConfig(env), {
  test: { include: ["scripts/*.perf.ts"], maxWorkers: 1 },
}));
