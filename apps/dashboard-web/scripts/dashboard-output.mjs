import { resolve } from "node:path";

const configuredOutputDir =
  process.env.VITE_PERDURA_DASHBOARD_OUTPUT_DIR?.trim();

export const dashboardOutputDir = configuredOutputDir
  ? resolve(configuredOutputDir)
  : resolve(
      import.meta.dirname,
      "../../../packages/perdura/src/perdura/assets/dashboard",
    );
