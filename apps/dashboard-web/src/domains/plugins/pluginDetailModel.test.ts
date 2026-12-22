import { describe, expect, it } from "vitest";
import type { PluginBindingsViewOutput, DashboardPluginCatalogFamilyViewOutput } from "@/generated/ui/schemas";
import { describePluginRemovalRefusal, reconcilePluginSelection, resolveExactVersion, resolvePluginBinding } from "./pluginDetailModel";
const families: readonly DashboardPluginCatalogFamilyViewOutput[] = [
  {
    latest_version: "2.0.0",
    name: "browser",
    versions: [
      {
        content_digest: "a".repeat(64),
        description: "Browser runtime",
        display_description: "Browser runtime",
        artifact_location: "builtin",
        components: [],
        removable: false, core: false,
        surfaces: ["tool", "config"],
        version: "2.0.0",
      },
      {
        content_digest: "b".repeat(64),
        description: "Previous browser runtime",
        display_description: "Previous browser runtime",
        artifact_location: "builtin",
        components: [],
        removable: false, core: false,
        surfaces: ["tool", "config"],
        version: "1.0.0",
      },
    ],
  },
  {
    latest_version: "1.0.0",
    name: "im",
    versions: [
      {
        content_digest: "c".repeat(64),
        description: "IM provider",
        display_description: "IM provider",
        artifact_location: "catalog",
        components: [],
        removable: true, core: false,
        surfaces: ["im"],
        version: "1.0.0",
      },
    ],
  },
];


const bindings: PluginBindingsViewOutput = { instance: [{ config_state: "ready", content_digest: "a".repeat(64), enabled_surfaces: ["tool"], load_state: "loaded", name: "browser", version: "2.0.0" }] };
describe("Instance Plugin catalog", () => {
  it("resolves only the actual Instance binding", () => {
    expect(resolvePluginBinding(bindings, "browser")?.version).toBe("2.0.0");
    expect(resolvePluginBinding(bindings, "im")).toBeNull();
  });
  it("preserves selected visible family and exact versions", () => {
    expect(reconcilePluginSelection(families, "im")).toBe("im");
    expect(reconcilePluginSelection(families, "absent")).toBe("browser");
    expect(resolveExactVersion(families[0], "1.0.0")?.description).toBe("Previous browser runtime");
    expect(resolveExactVersion(families[0], "missing")).toBeNull();
  });
  it("states exact Context references that prevent package removal", () => {
    expect(describePluginRemovalRefusal({ kind: "bound", references: [{ scope: "context", context_id: "research" }], inferences: [] })).toContain("research");
  });
});
