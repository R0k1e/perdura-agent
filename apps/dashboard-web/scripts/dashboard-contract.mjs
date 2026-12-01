import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

export const dashboardContractIdentity = createHash("sha256")
  .update(readFileSync(new URL("../../../schemas/openapi/ui-v1.json", import.meta.url)))
  .digest("hex");
