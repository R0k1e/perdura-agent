import { resolve } from "node:path";

export const nativeFrontendDist = resolve(
  import.meta.dirname,
  "../src-tauri/target/native-frontend",
);
export const nativeFrontendAssetsDir = "dashboard/app/assets";
export const nativeFrontendAssetBase = "/";
